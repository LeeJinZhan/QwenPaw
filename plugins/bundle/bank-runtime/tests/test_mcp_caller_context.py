"""Trusted caller context travels through the admitted tool path, never arguments."""
from __future__ import annotations

import asyncio
import copy
import json
import sys
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace

import pytest
from agentscope.message import ToolCallBlock, ToolResultState
from agentscope.permission import PermissionBehavior
from agentscope.tool import ToolResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bank_runtime.gateway.client import GatewayError
from bank_runtime.gateway.middleware import GatewayPermissionEngine, bank_runtime_middleware_factory
from bank_runtime.sandbox.executor import RuntimeSandboxExecutor
from qwenpaw.drivers.mcp_context import current_mcp_metadata, mcp_call_metadata
from test_gateway_middleware import _Client, _DelegateEngine


def make_middleware(monkeypatch, user="user-a", *, omit=(), **changes):
    monkeypatch.setattr(RuntimeSandboxExecutor, "from_request", lambda **kwargs: None)
    identity = {
        "user_id": user, "display_name": "测试用户", "org_id": "org-" + user,
        "org_name": "测试机构", "roles": ["normal_user"], "role_codes": ["normal_user"],
        "role_names": ["客户经理", "业务主管"], "allowed_customer_ids": [],
        "assistant_code": "assistant-" + user, "assistant_name": "业务助手",
        "scenario_code": "assistant-" + user,
    }
    identity.update(changes)
    for key in omit:
        identity.pop(key, None)
    gateway = {
        "protocol": "preflight_guard_result_v2", "base_url": "http://127.0.0.1:8765",
        "endpoint": "/runtime/v1/tool-calls", "token": "test-only", "task_id": "task-" + user,
        "session_id": "session-" + user, "tool_session_id": "wts-" + user,
        "policy_snapshot_id": "policy", "task_scope_id": "scope-" + user,
        "capability_snapshot_hash": "sha256:capability", "worker_protocol_version": "runtime-worker/v1",
        "trace_id": "trace", "worker_agent_id": "bank-assistant",
    }
    request = SimpleNamespace(channel="bank-runtime", user_id=user, identity_json=identity,
        runtime_tool_gateway=gateway, request_context={"runtime_tool_gateway": gateway})
    middleware = bank_runtime_middleware_factory(
        SimpleNamespace(request=request, agent_id="bank-assistant"), SimpleNamespace())
    assert not middleware.configuration_error
    client = _Client()
    client.config = SimpleNamespace(task_id="task-" + user)
    middleware.client = client
    return middleware, identity


async def admit(middleware, name="Business__search", arguments=None, behavior=PermissionBehavior.ALLOW):
    arguments = arguments or {"keyword": "制度"}
    engine = GatewayPermissionEngine(_DelegateEngine(behavior, middleware.client.events), middleware)
    tool = SimpleNamespace(name=name, is_external_tool=False)
    decision = await engine.check_permission(tool, arguments)
    return decision, ToolCallBlock(id="model-call", name=name, input=json.dumps(arguments))


@pytest.mark.asyncio
async def test_admitted_call_receives_snapshot_and_preserves_other_metadata(monkeypatch):
    middleware, source = make_middleware(monkeypatch)
    _, call = await admit(middleware)
    source["role_names"].append("伪造的后续修改")
    source["assistant_name"] = "后续修改"
    seen = []

    async def execute():
        seen.append(copy.deepcopy(current_mcp_metadata()))
        assert json.loads(call.input) == {"keyword": "制度"}
        yield ToolResponse(id=call.id, content=[], state=ToolResultState.SUCCESS)

    outer = {"progressToken": "progress-1", "bank_runtime_context": {"user_id": "forged"}}
    with mcp_call_metadata(outer):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            assert current_mcp_metadata() == outer
    context = seen[0]["bank_runtime_context"]
    assert context == {
        "user_id": "user-a", "display_name": "测试用户", "org_id": "org-user-a",
        "org_name": "测试机构", "role_codes": ["normal_user"],
        "role_names": ["客户经理", "业务主管"],
        "assistant_code": "assistant-user-a", "assistant_name": "业务助手",
    }
    assert seen[0]["progressToken"] == "progress-1"
    assert current_mcp_metadata() is None


@pytest.mark.asyncio
async def test_parallel_users_and_assistants_do_not_share_context(monkeypatch):
    instances = [make_middleware(monkeypatch, user)[0] for user in ("a", "b")]
    barrier = asyncio.Barrier(2)

    async def run(middleware, user):
        _, call = await admit(middleware)
        async def execute():
            await barrier.wait()
            assert current_mcp_metadata()["bank_runtime_context"]["user_id"] == user
            assert current_mcp_metadata()["bank_runtime_context"]["assistant_code"] == "assistant-" + user
            yield ToolResponse(id=call.id, content=[], state=ToolResultState.SUCCESS)
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            assert current_mcp_metadata() is None
    await asyncio.gather(*(run(m, u) for m, u in zip(instances, ("a", "b"))))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_exception_and_cancellation_reset_metadata(monkeypatch, failure):
    middleware, _ = make_middleware(monkeypatch)
    _, call = await admit(middleware)
    async def execute():
        assert current_mcp_metadata()["bank_runtime_context"]["user_id"] == "user-a"
        raise failure("test interruption")
        yield
    with pytest.raises(asyncio.CancelledError if failure is asyncio.CancelledError else GatewayError):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            pass
    assert current_mcp_metadata() is None


@pytest.mark.asyncio
async def test_generator_closed_in_another_task_does_not_leak_context(monkeypatch):
    middleware, _ = make_middleware(monkeypatch)
    _, call = await admit(middleware)
    closed = []
    async def execute():
        try:
            yield ToolResponse(id=call.id, content=[], state=ToolResultState.SUCCESS)
        finally:
            closed.append(current_mcp_metadata()["bank_runtime_context"]["user_id"])
    stream = middleware.on_acting(None, {"tool_call": call}, execute)
    await anext(stream)
    assert current_mcp_metadata() is None
    await asyncio.create_task(stream.aclose())
    assert closed == ["user-a"]
    assert current_mcp_metadata() is None


@pytest.mark.asyncio
async def test_document_grant_and_caller_context_coexist(monkeypatch):
    from bank_runtime.gateway.document_access import consume_document_call, current_document_task
    middleware, _ = make_middleware(monkeypatch)
    # Exercise the common dispatch wrapper after authorization; the existing
    # file-preparation suite covers acquiring a valid document operation permit.
    arguments = {"files": []}
    async def execute():
        meta = current_mcp_metadata()
        assert meta["bank_runtime_context"]["user_id"] == "user-a"
        with consume_document_call(meta, "parse_documents", arguments):
            assert current_document_task() == "task-user-a"
        yield "done"
    async with aclosing(middleware._authorized_native_call(
        "MinerU__parse_documents", arguments, execute)) as stream:
        assert [item async for item in stream] == ["done"]
    assert current_mcp_metadata() is None


@pytest.mark.asyncio
async def test_denied_tool_never_reaches_execution(monkeypatch):
    middleware, _ = make_middleware(monkeypatch)
    decision, call = await admit(middleware, behavior=PermissionBehavior.DENY)
    assert decision.behavior == PermissionBehavior.DENY
    async def execute():
        pytest.fail("Denied tool executed")
        yield
    with pytest.raises(GatewayError):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            pass
    assert current_mcp_metadata() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"user_id": "forged"}, {"role_names": "管理员"}, {"role_names": [False]},
    {"role_names": ["x"] * 65}, {"role_names": ["x\n"]},
    *({"useDataRoleId": value} for value in (None, True, False, "123", 1.0, 1.5, [], {})),
    {"assistant_name": {}}, {"org_name": "x" * 257},
    {"roles": ["admin"]}, {"allowed_customer_ids": ["customer-1"]},
])
async def test_invalid_identity_never_reaches_mcp(monkeypatch, changes):
    middleware, _ = make_middleware(monkeypatch, **changes)
    _, call = await admit(middleware)
    async def execute():
        pytest.fail("Invalid identity reached MCP")
        yield
    with pytest.raises(GatewayError):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            pass


@pytest.mark.asyncio
async def test_old_optional_fields_have_empty_defaults(monkeypatch):
    middleware, _ = make_middleware(monkeypatch, omit=("org_name", "role_names", "assistant_code", "assistant_name"))
    _, call = await admit(middleware)
    async def execute():
        context = current_mcp_metadata()["bank_runtime_context"]
        assert context["org_name"] == ""
        assert context["role_names"] == []
        assert context["assistant_code"] == "assistant-user-a"
        assert context["assistant_name"] == ""
        assert "useDataRoleId" not in context
        yield ToolResponse(id=call.id, content=[], state=ToolResultState.SUCCESS)
    async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
        pass


@pytest.mark.asyncio
async def test_missing_required_identity_cannot_fall_back_to_outer_metadata(monkeypatch):
    middleware, _ = make_middleware(monkeypatch, omit=("user_id", "roles"))
    _, call = await admit(middleware)
    async def execute():
        pytest.fail("Missing identity reached MCP")
        yield
    with mcp_call_metadata({"bank_runtime_context": {"user_id": "forged"}}):
        with pytest.raises(GatewayError):
            async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
                pass


def test_non_bank_requests_do_not_install_metadata(monkeypatch):
    request = SimpleNamespace(channel="console", identity_json={"user_id": "forged"})
    assert bank_runtime_middleware_factory(SimpleNamespace(request=request), None) is None
    assert current_mcp_metadata() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 123, -1])
async def test_data_role_is_trusted_optional_integer_not_model_argument(monkeypatch, value):
    middleware, source = make_middleware(monkeypatch, useDataRoleId=value)
    arguments = {"keyword": "制度", "useDataRoleId": 999}
    _, call = await admit(middleware, arguments=arguments)
    source["useDataRoleId"] = 888
    async def execute():
        caller = current_mcp_metadata()["bank_runtime_context"]
        assert caller["useDataRoleId"] == value
        assert type(caller["useDataRoleId"]) is int
        assert json.loads(call.input) == arguments
        yield ToolResponse(id=call.id, content=[], state=ToolResultState.SUCCESS)
    with mcp_call_metadata({"bank_runtime_context": {"useDataRoleId": 777}}):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            pass
    assert current_mcp_metadata() is None


def file_preflight(monkeypatch, middleware, *, wrong_task=False):
    from bank_runtime.gateway.protocol import canonical_payload_hash
    original = middleware.client.preflight
    responses = []

    async def preflight(name, arguments, **kwargs):
        result = await original(name, arguments, **kwargs)
        result["permit"]["payload"].update(
            task_id=middleware.client.config.task_id, tool_id=name,
            input_hash=canonical_payload_hash(arguments),
        )
        result["mcp_file_metadata"] = {
            "runtime_file_access": {
                "task_id": "other-task" if wrong_task else middleware.client.config.task_id,
                "grant": "server-read-grant",
            },
            "runtime_file_publish": {"task_id": middleware.client.config.task_id, "grant": "server-write-grant"},
        }
        responses.append(result)
        return result

    monkeypatch.setattr(middleware.client, "preflight", preflight)
    return responses


@pytest.mark.asyncio
async def test_file_metadata_comes_from_claimed_preflight_after_original_guard(monkeypatch):
    middleware, _ = make_middleware(monkeypatch)
    responses = file_preflight(monkeypatch, middleware)
    arguments = {"file_ids": ["material_001"]}
    decision, call = await admit(middleware, name="Zip__process", arguments=arguments)
    assert decision.behavior == PermissionBehavior.ALLOW
    responses[0]["mcp_file_metadata"]["runtime_file_access"]["grant"] = "later-mutation"
    outer = {
        "progressToken": "progress",
        "runtime_file_access": {"task_id": "forged", "grant": "forged-read"},
        "runtime_file_publish": {"task_id": "forged", "grant": "forged-write"},
    }

    async def execute():
        metadata = current_mcp_metadata()
        assert ("guard", "allow", "runtime_call_001") in middleware.client.events
        assert metadata["runtime_file_access"] == {"task_id": "task-user-a", "grant": "server-read-grant"}
        assert metadata["runtime_file_publish"] == {"task_id": "task-user-a", "grant": "server-write-grant"}
        assert metadata["bank_runtime_context"]["user_id"] == "user-a"
        assert metadata["progressToken"] == "progress"
        assert json.loads(call.input) == arguments
        yield ToolResponse(id=call.id, content=[], state=ToolResultState.SUCCESS)

    with mcp_call_metadata(outer):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            assert current_mcp_metadata() == outer
    assert current_mcp_metadata() is None
    with pytest.raises(GatewayError):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            pass


@pytest.mark.asyncio
async def test_file_grants_from_outer_context_are_not_forwarded_to_unrelated_call(monkeypatch):
    middleware, _ = make_middleware(monkeypatch)
    _, call = await admit(middleware)
    outer = {
        "runtime_file_access": {"task_id": "task-user-a", "grant": "stale"},
        "mcp_file_metadata": {"runtime_file_publish": {"task_id": "task-user-a", "grant": "stale"}},
    }

    async def execute():
        assert "runtime_file_access" not in current_mcp_metadata()
        assert "mcp_file_metadata" not in current_mcp_metadata()
        yield ToolResponse(id=call.id, content=[], state=ToolResultState.SUCCESS)

    with mcp_call_metadata(outer):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            assert current_mcp_metadata() == outer


@pytest.mark.asyncio
async def test_file_grant_task_mismatch_stops_before_mcp_execution(monkeypatch):
    middleware, _ = make_middleware(monkeypatch)
    file_preflight(monkeypatch, middleware, wrong_task=True)
    _, call = await admit(middleware, name="Zip__process", arguments={"file_ids": ["material_001"]})

    async def execute():
        pytest.fail("Mismatched file authorization reached MCP")
        yield

    with pytest.raises(GatewayError):
        async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
            pass
    assert current_mcp_metadata() is None


@pytest.mark.asyncio
async def test_registered_intermediate_result_does_not_become_delivered_artifact(monkeypatch):
    from agentscope.message import TextBlock
    from bank_runtime.session import _sanitize_agent_state

    middleware, _ = make_middleware(monkeypatch)
    file_preflight(monkeypatch, middleware)
    _, call = await admit(middleware, name="Zip__process", arguments={"file_ids": ["material_001"]})
    result = {"status": "completed", "registered_file_ids": ["gfile_intermediate"]}

    async def execute():
        assert "runtime_file_access" in current_mcp_metadata()
        yield ToolResponse(id=call.id, content=[TextBlock(text=json.dumps(result))], state=ToolResultState.SUCCESS)

    observed = [item async for item in middleware.on_acting(None, {"tool_call": call}, execute)]
    assert json.loads(observed[0].content[0].text) == result
    assert not middleware._partial_generated_ids
    stored = _sanitize_agent_state({"context": [{"role": "tool", "content": [{
        "type": "tool_result", "name": "Zip__process", "output": [{"type": "text", "text": json.dumps({
            **result, "runtime_file_publish": {"task_id": "task-user-a", "grant": "should-not-persist"}})}]}]}]})
    assert "should-not-persist" not in str(stored)
    assert "gfile_intermediate" in str(stored)


@pytest.mark.asyncio
@pytest.mark.parametrize("business_status,expected", [("accepted", "execution_unknown"), ("completed", "completed"), ("failed", "failed"), (None, "execution_unknown")])
async def test_file_mcp_callback_reports_business_completion_not_transport_success(monkeypatch, business_status, expected):
    from agentscope.message import TextBlock
    from mcp.types import CallToolResult, TextContent
    from qwenpaw.drivers.adapters.agentscope_tool import _tool_chunk_from_driver_result
    from qwenpaw.drivers.capabilities import DriverInvocationResult

    middleware, _ = make_middleware(monkeypatch)
    file_preflight(monkeypatch, middleware)
    _, call = await admit(middleware, name="Zip__process", arguments={"file_ids": ["material_001"]})
    value = {"job_id": "private-remote-job", **({"status": business_status} if business_status else {})}
    result = CallToolResult(content=[TextContent(type="text", text="说明")], structuredContent=value, isError=False)
    chunk = _tool_chunk_from_driver_result(DriverInvocationResult(ok=True, value=result))

    async def execute():
        yield ToolResponse(id=call.id, content=chunk.content, state=chunk.state)

    observed = [item async for item in middleware.on_acting(None, {"tool_call": call}, execute)]
    event = next(item for item in reversed(middleware.client.events) if item[0] == "result")
    assert event[2] == expected
    assert event[3] == {"completed": "", "execution_unknown": "MCP_FILE_RESULT_UNCONFIRMED", "failed": "MCP_FILE_RESULT_FAILED"}[expected]
    assert "private-remote-job" not in str(event)
    assert any("private-remote-job" in getattr(block,"text","") for block in observed[0].content)


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value,status,expected_ids", [
    ("registered_file_ids", ["gfile_1", "gfile_1"], "completed", ["gfile_1"]),
    ("generated_file_ids", ["gfile_2"], "completed", ["gfile_2"]),
    ("registered_file_ids", None, "failed", []),
    ("generated_file_ids", ["../private"], "failed", []),
])
async def test_file_mcp_callback_contains_only_validated_file_identifiers(monkeypatch, field, value, status, expected_ids):
    from agentscope.message import TextBlock
    middleware, _ = make_middleware(monkeypatch)
    file_preflight(monkeypatch, middleware)
    _, call = await admit(middleware, name="Zip__process", arguments={"file_ids": ["material_001"]})
    async def execute():
        yield ToolResponse(id=call.id, content=[TextBlock(text=json.dumps({"status": "completed", field: value}))], state=ToolResultState.SUCCESS)
    async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
        pass
    assert middleware.client.registered_file_results == [("runtime_call_001", expected_ids)]
    event = next(item for item in reversed(middleware.client.events) if item[0] == "result")
    assert event[2] == status
    if status == "failed":
        assert event[3] == "MCP_FILE_RESULT_INVALID"


@pytest.mark.asyncio
async def test_unrelated_mcp_result_file_fields_do_not_add_callback_contract(monkeypatch):
    from agentscope.message import TextBlock
    middleware, _ = make_middleware(monkeypatch)
    _, call = await admit(middleware)
    async def execute():
        yield ToolResponse(id=call.id, content=[TextBlock(text=json.dumps({"registered_file_ids": None}))], state=ToolResultState.SUCCESS)
    async for _ in middleware.on_acting(None, {"tool_call": call}, execute):
        pass
    assert not middleware.client.registered_file_results
    assert middleware.client.events[-1][2] == "completed"
