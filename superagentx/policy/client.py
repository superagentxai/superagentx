
from __future__ import annotations

import inspect
import os
import typing

from typing import Any, Callable

from openai.types.chat import ChatCompletion
from superagentx.llm.models import ChatCompletionParams
from superagentx.utils.helper import (
    iter_to_aiter,
    ptype_to_json_scheme,
)
from superagentx_governance import GovernanceClient


class PolicyClient:
    """
    SuperAgentX adapter around the Governance SDK.

    Authorization:
        Uses:
            SUPERAGENTX_GOVERNANCE_GATEWAY_ENDPOINT
            SUPERAGENTX_GOVERNANCE_GATEWAY_TOKEN

    Chat Completion:
        Uses:
            llm_config.model
            llm_config.base_url
            SUPERAGENTX_GATEWAY_TOKEN

    Tool JSON:
        Generates OpenAI-compatible function tool definitions
        using SuperAgentX's existing type conversion utilities.

    A fresh GovernanceClient is created for every request to ensure
    that aiohttp sessions are properly closed.
    """

    def __init__(
        self,
        gateway_url: str | None = None,
        gateway_token: str | None = None,
        timeout: float = 60.0,
    ) -> None:

        # Store explicitly supplied values only. Environment variables are
        # resolved when a request is made because the worker may inject them
        # after this module-level PolicyClient instance is created.
        self.gateway_url = gateway_url
        self.gateway_token = gateway_token
        self.timeout = timeout

    # =========================================================
    # CLIENT CREATION
    # =========================================================

    def _create_client(
        self,
        gateway_url: str | None = None,
        gateway_token: str | None = None,
    ) -> GovernanceClient:
        """Create a Governance SDK client using request-time configuration.

        Resolve environment variables here rather than in __init__. This is
        important for CLI workers where env_vars can be populated after this
        module (and its shared PolicyClient instance) has been imported.
        """

        resolved_gateway_url = (
            gateway_url
            or self.gateway_url
            or os.getenv("SUPERAGENTX_GOVERNANCE_GATEWAY_ENDPOINT")
        )

        resolved_gateway_token = (
            gateway_token
            or self.gateway_token
            or os.getenv("SUPERAGENTX_GOVERNANCE_GATEWAY_TOKEN")
        )

        if not resolved_gateway_url:
            raise ValueError(
                "Governance Gateway URL is not configured. "
                "Set SUPERAGENTX_GOVERNANCE_GATEWAY_ENDPOINT."
            )

        if not resolved_gateway_token:
            raise ValueError(
                "Governance Gateway token is not configured. "
                "Set SUPERAGENTX_GOVERNANCE_GATEWAY_TOKEN."
            )

        return GovernanceClient(
            gateway_url=resolved_gateway_url,
            gateway_token=resolved_gateway_token,
            timeout=self.timeout,
        )

    # =========================================================
    # CONFIGURATION HELPERS
    # =========================================================

    @staticmethod
    def _get_config_value(
        config: Any,
        key: str,
    ) -> Any:
        """
        Read configuration from either a dictionary or an object.
        """

        if isinstance(config, dict):
            return config.get(key)

        return getattr(config, key, None)

    # =========================================================
    # TOOL JSON
    # =========================================================

    async def get_tool_json(
        self,
        *,
        func: Callable,
    ) -> dict:
        """
        Generate OpenAI-compatible function tool schema.

        Uses the same schema-generation logic as OpenAIClient.

        This method runs locally and does not make a Gateway API request.
        """

        if not callable(func):
            raise TypeError(
                "func must be callable."
            )

        func_name = func.__name__

        doc_str = inspect.getdoc(func)

        properties = {}

        type_hints = typing.get_type_hints(func)

        signature = inspect.signature(func)

        required = []

        async for param, param_type in iter_to_aiter(
            type_hints.items()
        ):

            if param == "return":
                continue

            param_type_name = getattr(
                param_type,
                "__name__",
                None,
            )

            if not param_type_name:
                raise TypeError(
                    f"Unsupported parameter annotation "
                    f"for '{param}': {param_type}"
                )

            param_type_schema = await ptype_to_json_scheme(
                param_type_name
            )

            if param_type_schema == "array":

                if hasattr(param_type, "__args__"):

                    properties[param] = {
                        "type": "array",
                        "description": (
                            f"The {param.replace('_', ' ')}."
                        ),
                        "items": {
                            "type": await ptype_to_json_scheme(
                                param_type.__args__[0].__name__
                            )
                        },
                    }

                else:

                    properties[param] = {
                        "type": "array",
                        "description": (
                            f"The {param.replace('_', ' ')}."
                        ),
                        "items": {
                            "type": "object"
                        },
                    }

            else:

                properties[param] = {
                    "type": param_type_schema,
                    "description": (
                        f"The {param.replace('_', ' ')}."
                    ),
                }

        # Identify mandatory parameters.
        for param_name, parameter in signature.parameters.items():

            if (
                param_name in properties
                and parameter.default is inspect.Parameter.empty
            ):
                required.append(param_name)

        return {
            "type": "function",
            "function": {
                "name": func_name,
                "description": doc_str or "",
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }

    # =========================================================
    # GOVERNANCE EVALUATION
    # =========================================================

    async def evaluate(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Execute input authorization or output review.

        Uses:
            SUPERAGENTX_GOVERNANCE_GATEWAY_ENDPOINT
            SUPERAGENTX_GOVERNANCE_GATEWAY_TOKEN

        The workflow execution_id is forwarded unchanged.
        """

        required = (
            "source",
            "principal",
        )

        missing = [
            key
            for key in required
            if key not in payload
        ]

        if missing:
            raise ValueError(
                "Missing required governance payload fields: "
                f"{', '.join(missing)}"
            )

        client = self._create_client(
            gateway_url=self.gateway_url,
            gateway_token=self.gateway_token,
        )

        async with client:

            return await client.authorize(
                source=payload["source"],
                principal=payload["principal"],
                query=payload.get("query"),
                policy_ids=payload.get("policy_ids"),
                policy_group_ids=payload.get("policy_group_ids"),
                execution_id=payload.get("execution_id"),
            )

    # =========================================================
    # CHAT COMPLETION
    # =========================================================

    async def chat_completion(
        self,
        *,
        chat_completion_params: ChatCompletionParams,
        llm_config: Any,
        execution_id: str | None = None,
    ) -> ChatCompletion:
        """
        Execute chat completion through Governance Gateway.

        Uses:
            llm_config.model
            llm_config.base_url
            SUPERAGENTX_GATEWAY_TOKEN

        The workflow execution_id is forwarded unchanged.
        """

        if chat_completion_params is None:
            raise ValueError(
                "chat_completion_params cannot be None."
            )

        if llm_config is None:
            raise ValueError(
                "LLM configuration is required for Gateway chat completion."
            )

        # -----------------------------------------------------
        # Resolve model and Gateway URL from LLM configuration.
        # -----------------------------------------------------

        model = self._get_config_value(
            llm_config,
            "model",
        )

        gateway_url = self._get_config_value(
            llm_config,
            "base_url",
        )

        # Chat completion uses a separate Gateway token.
        gateway_token = os.getenv(
            "SUPERAGENTX_GATEWAY_TOKEN"
        )

        if not model:
            raise ValueError(
                "Model is missing from llm_config.model."
            )

        if not gateway_url:
            raise ValueError(
                "Gateway URL is missing from llm_config.base_url."
            )

        if not gateway_token:
            raise ValueError(
                "SUPERAGENTX_GATEWAY_TOKEN is not configured."
            )

        # -----------------------------------------------------
        # Prepare OpenAI-compatible request parameters.
        # -----------------------------------------------------

        params = chat_completion_params.model_dump(
            mode="json",
            exclude_none=True,
        )

        # Model must come from llm_config.
        params.pop("model", None)

        messages = params.pop(
            "messages",
            None,
        )

        if not messages:
            raise ValueError(
                "At least one chat message is required."
            )

        stream = params.pop(
            "stream",
            False,
        )

        if stream:
            raise NotImplementedError(
                "Streaming is not supported by Governance Gateway."
            )

        # -----------------------------------------------------
        # Execute Gateway chat completion.
        # -----------------------------------------------------

        client = self._create_client(
            gateway_url=gateway_url,
            gateway_token=gateway_token,
        )

        async with client:

            response = await client.chat_completions(
                model=model,
                messages=messages,
                stream=False,
                execution_id=execution_id,
                **params,
            )

        # -----------------------------------------------------
        # Validate OpenAI-compatible response.
        # -----------------------------------------------------

        if not isinstance(response.data, dict):
            raise ValueError(
                "Invalid chat completion response from Governance Gateway."
            )

        return ChatCompletion.model_validate(
            response.data
        )


# =============================================================
# SHARED POLICY CLIENT INSTANCE
# =============================================================

policy_client = PolicyClient()
