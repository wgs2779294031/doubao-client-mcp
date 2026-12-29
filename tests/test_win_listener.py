"""Synthetic Win32 listener tables. No system queries or network operations."""
import ctypes as ct
from pathlib import Path
import socket
import struct
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import win_listener as win


PORT = 0x1234
PID = 2468
CREATED = 0x01DCFDBA98765432


def row4(address="127.0.0.1", port=PORT, pid=PID, state=2):
    return (struct.pack("<I", state) + socket.inet_pton(socket.AF_INET, address)
            + struct.pack("!H", port) + bytes(10) + struct.pack("<I", pid))


def row6(address="::1", port=PORT, pid=PID, scope=0):
    return (socket.inet_pton(socket.AF_INET6, address) + struct.pack("!IH", scope, port)
            + bytes(26) + struct.pack("<II", 2, pid))


def table(*rows):
    return struct.pack("<I", len(rows)) + b"".join(rows)


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.tables = {socket.AF_INET: table(row4()), socket.AF_INET6: table()}
        self.buffers = []
        self.query = Mock(side_effect=self.fill)
        self.kernel = Mock()
        self.kernel.OpenProcess.return_value = 0x101010101
        self.kernel.GetProcessTimes.side_effect = self.times
        self.kernel.CloseHandle.return_value = True
        for guard in (
            patch.object(win, "_api", return_value=(self.query, self.kernel)),
            patch.object(ct, "WinError", create=True, side_effect=lambda code: OSError(code, "mock")),
            patch.object(ct, "get_last_error", create=True, return_value=5),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def times(self, handle, created, *unused):
        created._obj.dwLowDateTime = CREATED & 0xFFFFFFFF
        created._obj.dwHighDateTime = CREATED >> 32
        return True

    def fill(self, buf, size, ordered, family, table_class, reserved):
        self.assertEqual((ordered, table_class, reserved), (False, 3, 0))
        self.buffers.append(buf)
        data = self.tables[family]
        if isinstance(data, int):
            return data
        size._obj.value = len(data)
        if len(data) > len(buf):
            return 122
        ct.memmove(buf, data, len(data))
        return 0

    def tearDown(self):
        for buf in self.buffers:
            self.assertEqual(buf.raw, bytes(len(buf)))

    def test_ipv4_and_dual_stack(self):
        for v6 in (table(), table(row6()), table(row6(), row6())):
            self.tables[socket.AF_INET6] = v6
            self.assertEqual(win.identity(PORT), (PID, CREATED))
            self.kernel.OpenProcess.assert_called_with(0x1000, False, PID)
            self.kernel.CloseHandle.assert_called_with(0x101010101)

    def test_empty_or_unrelated_ports(self):
        self.tables[socket.AF_INET] = table()
        self.assertIsNone(win.identity(PORT))
        self.tables[socket.AF_INET] = table(row4("0.0.0.0", port=0x3412, pid=100))
        self.tables[socket.AF_INET6] = table(row6("::", port=PORT + 1, pid=102))
        self.assertIsNone(win.identity(PORT))
        self.kernel.OpenProcess.assert_not_called()

    def test_invalid_bindings(self):
        for v4, v6 in [
            (table(), table(row6())),
            (table(row4(), row4("0.0.0.0")), table()),
            (table(row4("127.0.0.2")), table()),
            (table(row4(), row4(pid=3)), table()),
            (table(row4()), table(row6(pid=3))),
            (table(row4()), table(row6(), row6(pid=3))),
            (table(row4()), table(row6("::"))),
            (table(row4()), table(row6("::ffff:127.0.0.1"))),
            (table(row4()), table(row6(scope=2))),
            (table(row4(pid=0)), table()),
            (table(row4(state=5)), table()),
        ]:
            self.tables = {socket.AF_INET: v4, socket.AF_INET6: v6}
            with self.subTest(v4=v4, v6=v6), self.assertRaises(OSError):
                win.identity(PORT)
        self.kernel.OpenProcess.assert_not_called()

    def test_bounded_resize_and_multiple_rows(self):
        self.tables[socket.AF_INET] = table(*([row4(port=1)] * 180), row4())
        self.tables[socket.AF_INET6] = table(row6(port=2), row6())
        self.assertEqual(win.identity(PORT), (PID, CREATED))
        self.tables[socket.AF_INET] = 122
        with self.assertRaises(OSError):
            win.identity(PORT)

    def test_unreadable_or_truncated_tables_do_not_mean_free(self):
        for family in self.tables:
            for data in (5, b"", b"\0" * 3, b"\xff" * 4, table(row4())[:-1]):
                with self.subTest(family=family, data=data), patch.dict(self.tables, {family: data}):
                    with self.assertRaises(OSError):
                        win.identity(PORT)
        self.kernel.OpenProcess.assert_not_called()

    def test_changed_owner_rejected_while_handle_open(self):
        def changed(*args):
            self.tables[socket.AF_INET] = table(row4(pid=PID + 1))
            return self.times(*args)
        self.kernel.GetProcessTimes.side_effect = changed
        with self.assertRaises(OSError):
            win.identity(PORT)
        self.kernel.CloseHandle.assert_called_once()

    def test_failed_process_lookup(self):
        self.kernel.OpenProcess.return_value = None
        with self.assertRaises(OSError):
            win.identity(PORT)
        self.kernel.CloseHandle.assert_not_called()
        self.kernel.OpenProcess.return_value = 1
        self.kernel.GetProcessTimes.side_effect = [False, True]  # failure, then invalid zero time
        for _ in range(2):
            with self.assertRaises(OSError):
                win.identity(PORT)
        self.assertEqual(self.kernel.CloseHandle.call_count, 2)

    def test_port_validation_precedes_query(self):
        for port in (True, None, "1234", 1.5, -1, 0, 65536):
            with self.assertRaises(OSError):
                win.identity(port)
        self.query.assert_not_called()

    def test_watch_exit_uses_one_handle_until_scope_ends(self):
        handle = self.kernel.OpenProcess.return_value
        wait = self.kernel.WaitForSingleObject
        wait.side_effect = [258, 258, 0, 0]
        with win.watch_exit((PID, CREATED)) as exited:
            self.kernel.OpenProcess.assert_called_once_with(0x101000, False, PID)
            self.kernel.GetProcessTimes.assert_called_once()
            self.assertIs(exited(25), False)
            self.assertIs(exited(15000), True)
            self.assertIs(exited(0), True)
            self.kernel.CloseHandle.assert_not_called()
        self.kernel.CloseHandle.assert_called_once_with(handle)
        with self.assertRaises(OSError):
            exited(0)
        self.assertEqual(wait.call_args_list, [call(handle, ms) for ms in (0, 25, 15000, 0)])
        self.query.assert_not_called()
        self.kernel.TerminateProcess.assert_not_called()

    def test_watch_refuses_reused_pid_and_already_exited(self):
        with self.assertRaises(OSError), win.watch_exit((PID, CREATED + 1)):
            self.fail("wrong creation time")
        self.kernel.WaitForSingleObject.assert_not_called()
        self.kernel.WaitForSingleObject.return_value = 0
        with self.assertRaises(OSError), win.watch_exit((PID, CREATED)):
            self.fail("process already exited")
        self.assertEqual(self.kernel.CloseHandle.call_count, 2)

    def test_watch_api_errors_and_caller_exception_release_handle(self):
        self.kernel.OpenProcess.return_value = None
        with self.assertRaises(OSError), win.watch_exit((PID, CREATED)):
            self.fail("OpenProcess failed")
        self.kernel.CloseHandle.assert_not_called()
        self.kernel.OpenProcess.return_value = 11
        self.kernel.WaitForSingleObject.side_effect = [0xFFFFFFFF, 258, 0xFFFFFFFF, 258, 128, 258]
        with self.assertRaises(OSError), win.watch_exit((PID, CREATED)):
            self.fail("initial wait failed")
        for _ in range(2):
            with self.assertRaises(OSError), win.watch_exit((PID, CREATED)) as exited:
                exited(5)
        with self.assertRaisesRegex(RuntimeError, "caller"), win.watch_exit((PID, CREATED)):
            raise RuntimeError("caller")
        self.assertEqual(self.kernel.CloseHandle.call_args_list, [call(11)] * 4)

    def test_watch_refuses_invalid_identity_and_infinite_wait(self):
        for invalid in (None, (), (PID,), (True, CREATED), (2**32, CREATED), (PID, False),
                        (PID, -1), (PID, 0), (PID, 2**64)):
            with self.subTest(identity=invalid), self.assertRaises(OSError), win.watch_exit(invalid):
                self.fail("invalid identity")
        self.kernel.OpenProcess.assert_not_called()
        self.kernel.WaitForSingleObject.return_value = 258
        with win.watch_exit((PID, CREATED)) as exited:
            for milliseconds in (None, 0.5, True, -1, 0xFFFFFFFF, 2**32):
                with self.subTest(milliseconds=milliseconds), self.assertRaises(OSError):
                    exited(milliseconds)
        self.kernel.WaitForSingleObject.assert_called_once_with(self.kernel.OpenProcess.return_value, 0)


if __name__ == "__main__":
    unittest.main()
