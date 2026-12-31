"""Session routing for the two static Coding Plan groups, independent of NOLIM."""

import litellm
from litellm.integrations.custom_logger import CustomLogger

from litellm_guardrails.responses_state import ResponsesStateError
from litellm_guardrails.session_affinity import GLM_ROUTES, current, reserve_candidates


def _unavailable():
    return litellm.ServiceUnavailableError(
        message="glm_session_route_unavailable", model="glm", llm_provider="openai"
    )


async def _cooling_down(route):
    from litellm.proxy.proxy_server import llm_router

    cooldowns = llm_router.health().cooldowns
    active = await cooldowns.async_get_active_cooldowns(model_ids=[route], parent_otel_span=None)
    return any(deployment == route for deployment, _ in active)


async def reserve_session(session):
    from litellm.proxy.proxy_server import llm_router

    await reserve_candidates(llm_router, session, _unavailable)


class GlmAffinity(CustomLogger):
    async def async_filter_deployments(self, model, healthy_deployments, **kwargs):
        session = current.get()
        if not session or not session.glm or not session.key:
            return healthy_deployments
        routes = {d["model_info"]["id"]: d for d in healthy_deployments}
        if model != session.model or not routes.keys() <= GLM_ROUTES[session.model]:
            raise _unavailable()
        try:
            return await session.narrow(routes, _cooling_down)
        except ResponsesStateError:
            raise _unavailable() from None

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        session = current.get()
        if session and session.glm and session.selected:
            route = (kwargs.get("model_info") or {}).get("id")
            if route != session.selected:
                raise _unavailable()
            session.sent = route
        return kwargs


guard = GlmAffinity()
