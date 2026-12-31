"""Plan locally. Only a permitted run enters the existing durable queue."""
import os
from pathlib import PurePosixPath, PureWindowsPath
import time

from . import idle, planning, queueing, routing, workflows
from .cdp_client import CancelledError


def register(add):
    text = dict(type="string", minLength=1)
    add("doubao_smart", "根据任务推荐对话、推理、代码、联网调研、附件、云电脑、图像、视频或多模型评审。"
        "默认 preview 仅做本地文字判断，不读取文件或访问桌面。run 会执行并可能消耗额度，"
        "需要 request_id。files 会上传，自动选择联网、云电脑和生成技能需显式允许。", {
            "question": text,
            "action": dict(type="string", enum=["preview", "run"], default="preview"),
            "intent": dict(type="string", enum=list(planning.INTENTS), default="auto",
                           description="显式指定任务类型优先。run 时也允许该类型对应的操作"),
            "request_id": dict(text, description="执行时必填。重试沿用原请求号与相同的任务参数"),
            "timeout": dict(type="integer", minimum=1, maximum=86400, default=600,
                            description="本轮调度时间预算，秒。进行中的客户端操作可能稍后返回"),
            "max_calls": dict(type="integer", minimum=1, default=1,
                              description="整项方案允许发出的提问总数，含汇总。不是金额或令牌上限"),
            "allow": dict(type="array", items=dict(type="string", enum=["web", "cloud", "image", "video"]),
                          uniqueItems=True, description="允许自动选择的操作。web 含多路调研"),
            "model": dict(text, description="单次提问指定模型完整名称，无法唯一匹配则停止"),
            "strategy": dict(type="string", enum=list(routing.STRATEGIES), description="单次普通对话的选模策略"),
            "mode": dict(type="string", enum=["chat", "work"],
                         description="默认普通对话，云电脑任务使用工作模式。显式选择 work 可能执行操作"),
            "env": dict(type="string", enum=["local", "cloud"],
                        description="仅工作模式。明确指定本地电脑或云电脑，省略时沿用当前工作环境"),
            "models": dict(type="array", items=text, minItems=2, uniqueItems=True,
                           description="多模型或多路调研使用的模型全名列表。未指定意图时优先多模型"),
            "synthesize": dict(type="boolean", default=True, description="多模型和多路调研追加一次汇总"),
            "synthesis_model": dict(text, description="汇总模型的全名"),
            "network": dict(type="string", enum=["verified", "prompt"], default="verified",
                            description="联网任务默认要求客户端开关可核验。prompt 只在问题中要求联网"),
            "files": dict(type="array", items=text, minItems=1, uniqueItems=True,
                          description="执行时要上传的附件绝对路径，仅限已授权的文件。预览不读取")
        }, ["question"])


def _prepare(args, api):
    intent = args.get("intent", "auto")
    files = args.get("files", [])
    models = args.get("models")
    synthesize = args.get("synthesize", True)
    plan = planning.plan(args["question"], intent=intent, has_files=bool(files),
                         model=args.get("model"), strategy=args.get("strategy"),
                         models=models, synthesize=synthesize)
    kind = plan["intent"]
    review = kind in ("panel", "research")
    mode = args.get("mode", plan["mode"])
    env = args.get("env", plan["env"])
    if kind == "cloud" and (mode != "work" or env != "cloud"):
        raise api._InputError("云电脑任务使用工作模式和云电脑环境")
    if mode != "work" and env:
        raise api._InputError("仅在明确选择工作模式时传入 env")
    if mode == "work" and plan["skill"]:
        raise api._InputError("图片和视频生成需要普通对话模式")
    plan.update(mode=mode, env=env)
    if review and ("strategy" in args or "model" in args or files):
        raise api._InputError("多路任务用 models 指定模型，不支持单独指定 model、strategy 或上传附件")
    if not review and any(k in args for k in ("models", "synthesize", "synthesis_model")):
        raise api._InputError("只在多模型评审或多路调研中指定模型列表和汇总选项")
    if kind == "cloud" and "strategy" in args:
        raise api._InputError("云电脑任务请用 model 指定完整模型名")
    if not plan["web_search"] and "network" in args:
        raise api._InputError("只有 web 或 research 任务可设置联网方式")
    if not synthesize and "synthesis_model" in args:
        raise api._InputError("已关闭汇总，不能再指定汇总模型")
    names = [args[k] for k in ("model", "synthesis_model") if k in args] + (models or [])
    if any(m != m.strip() for m in names):
        raise api._InputError("模型全名不能有首尾空白")
    if any(not (PureWindowsPath(path).is_absolute()
                or (os.name != "nt" and PurePosixPath(path).is_absolute())) for path in files):
        raise api._InputError("附件需要明确的绝对路径")

    if (mode == "chat" and not models and not plan["unclear_model_count"] and
            ((kind == "panel" and plan["requested_models"] is None) or plan["requested_models"] == 2)):
        models = ["快速", "专家"]
    if review:
        plan.update(models=models, synthesize=synthesize, synthesis_model=args.get("synthesis_model"))
    if plan["web_search"]:
        plan["network"] = args.get("network", "verified")
        if plan["network"] == "prompt":
            plan["web_search"] = None
    cost = plan["estimated_calls"]
    limit = args.get("max_calls", 1)
    required = {"web" if k == "research" else k for k in [kind, *plan["additional_intents"]]}
    required.intersection_update({"web", "cloud", "image", "video"})
    missing = sorted(required.difference(args.get("allow", []))) if intent == "auto" else []
    problems = []
    if kind == "panel" and mode == "work" and not models:
        problems.append("工作模式评审请用 models 列出实际可用的完整模型名")
    elif plan["unclear_model_count"] or (plan["requested_models"] and plan["requested_models"] != len(models or [])):
        problems.append("要求的模型数量与名单不符，请用 models 给出完整名单或明确指定 intent")
    if plan["additional_intents"]:
        problems.append("识别到多种无法一次执行的操作，请拆分任务或显式指定本次 intent")
    if missing:
        problems.append("请确认任务类型并在 allow 中列出对应操作，或显式指定 intent")
    if cost > limit:
        problems.append("预计需要 %d 次提问，超过 max_calls，本轮不会部分派发" % cost)
    if plan["requires_files"] and not files:
        problems.append("文件分析需要在 files 中明确提供已获准上传的附件")
    adapt = (mode == "chat" and intent == "auto" and "strategy" not in args and "model" not in args
             and plan.get("strategy") in ("reasoning", "code", "research"))
    plan.update(max_calls=limit, upload_count=len(files), missing_permissions=missing, allow_fast_fallback=adapt,
                runnable=not problems, issues=problems)
    return plan


def _dispatch(args, plan, cancel, api, deadline):
    key = "smart/" + args["request_id"]
    kind = plan["intent"]
    # Every intent uses the SAME queue key. A different question, set of
    # operations or workflow under an old id must fail before the first click.
    params = dict(question=args["question"], request_id=args["request_id"], timeout=args.get("timeout", 600))
    if args.get("files"):
        params["files"] = args["files"]
    if plan["web_search"]:
        params["web_search"] = True
    if kind in ("panel", "research", "cloud"):
        if kind != "cloud":
            params["mode"] = plan["mode"]
            if plan["env"]:
                params["env"] = plan["env"]
        if plan.get("models"):
            params["models"] = plan["models"]
        for option in ("synthesize", "synthesis_model", "model"):
            if option in args:
                params[option] = args[option]
        api._validate_args(plan["tool"], params)
        return workflows.run(kind, params, cancel, api, smart_key=key, deadline=deadline)
    if kind == "web" and plan["network"] == "prompt":
        params["question"] = "请联网查找公开资料，注明来源。无法联网时请明确说明。\n" + params["question"]
    timeout = params.pop("timeout")
    params.pop("request_id")
    params["mode"] = plan["mode"]
    if plan["env"]:
        params["env"] = plan["env"]
    if plan["model"]:
        params["preferred"] = [plan["model"]]
    for option in ("skill", "strategy"):
        if plan.get(option):
            params[option] = plan[option]
    request = dict(request_id=key, tasks=[params], timeout=timeout)
    api._validate_args("doubao_queue", request)
    contract = dict(intent=kind)
    if plan["allow_fast_fallback"]:
        contract["allow_fast_fallback"] = True
    result = queueing.run(request, cancel, api, contract=contract, deadline=deadline,
                          allow_fast_fallback=plan["allow_fast_fallback"])
    if result.get("results"):
        actual = result["results"][0].get("routing") or {}
        if actual.get("fallback"):
            result["warning"] = actual["reason"]
    return dict(result, request_id=args["request_id"], queue_request_id=key)


def run(args, cancel, api):
    deadline = time.monotonic() + args.get("timeout", 600)
    plan = _prepare(args, api)
    if args.get("action", "preview") == "preview":
        return dict(ok=True, status="preview", plan=plan)
    if not plan["runnable"]:
        return dict(ok=False, status="not_dispatched", plan=plan, error="。".join(plan["issues"]))
    if not args.get("request_id", "").strip():
        raise api._InputError("执行需要非空 request_id，续跑使用原请求号")
    def waiting():
        if cancel and cancel():
            raise CancelledError("调度已取消，请凭原请求号核对任务")
        if time.monotonic() >= deadline:
            raise queueing._Expired()
        return False

    try:
        with idle.lease(waiting):
            waiting()
            result = _dispatch(args, plan, cancel, api, deadline)
    except queueing._Expired:
        return dict(ok=True, status="pending", plan=plan, request_id=args["request_id"],
                    hint="本轮排队时间已用完，请沿用原请求号和参数续跑")
    if not result.get("ok") and "error" not in result:
        for item in result.get("results", []):
            if item.get("error"):
                result["error"] = item["error"]
                break
    return dict(result, plan=plan)
