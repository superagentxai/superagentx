
from enum import Enum
import os
import re
from typing import List, Optional, Any

from jinja2 import Environment
from pydantic import BaseModel, model_validator


# ==========================================================
# Utilities
# ==========================================================

def to_snake(s):
    if not isinstance(s, str):
        return s
    return '_'.join(
        re.sub(
            '([A-Z][a-z]+)', r' \1',
            re.sub(
                '([A-Z]+)', r' \1',
                s.replace('-', ' ')
            )
        ).split()
    ).lower()


def dict_to_snake(data: dict) -> dict:
    converted = {}

    for k, v in data.items():
        key = k if k.isupper() else to_snake(k) if isinstance(k, str) else k

        if k == "headers" and isinstance(v, dict):
            converted[key] = v  # keep header names exactly
        elif isinstance(v, dict):
            converted[key] = dict_to_snake(v)
        elif isinstance(v, list):
            converted[key] = [
                dict_to_snake(i) if isinstance(i, dict) else i
                for i in v
            ]
        else:
            converted[key] = v

    return converted


def list_to_snake_obj(value):
    """
    Converts:
        ["A", ["B", "C"]]
    into:
        [a, [b, c]]
    """
    if isinstance(value, list):
        return "[" + ", ".join(list_to_snake_obj(v) for v in value) + "]"
    else:
        return to_snake(value)


# ==========================================================
# Models
# ==========================================================

class LLM(BaseModel):
    title: str
    llm_config: dict


class HandlerConfig(BaseModel):
    title: str
    handler_name: str
    src_path: str
    attributes: dict | None = None


class PromptTemplateConfig(BaseModel):
    title: str
    prompt_type: str | None = None
    system_message: str | None = None

class EngineType(Enum):
    browser = "BROWSER"
    task = "TASK"
    default = "DEFAULT"

class EngineConfig(BaseModel):
    title: str
    handler: str | None = None
    llm: str | None = None
    prompt_template: str | None = None
    tools: list | None = None
    output_parser: Any | None = None
    engine_type: str | Enum | None = None
    instructions: List[Any] | None = None
    browser_engine_config: dict | None = None
    task_engine_config: dict | None = None

class AgentConfig(BaseModel):
    title: str
    goal: str | None = None
    role: str | None = None
    llm: str | None = None
    prompt_template: str | None = None
    agent_id: str | None = None
    name: str | None = None
    tool: str | None = None
    description: str | None = None
    capabilities: list[str] | None = None
    engines: List[Any] | None = None
    output_format: str | None = None

    # Normalized policy identifiers passed to Agent.
    policy_ids: list[str] | None = None
    policy_group_ids: list[str] | None = None
    enable_output_review: bool = True

    # human_approval: bool = False
    agents_config: dict | None = None
    max_retry: int = 5

    @model_validator(mode="before")
    @classmethod
    def extract_policy_identifiers(cls, values):
        """
        Convert incoming policy objects into ID lists.

        Supports:
            policies: [{"policyId": "...", "enabled": true}]
            policyGroups: [{"policyGroupId": "...", "enabled": true}]

        Also supports snake_case keys after dict_to_snake().
        Explicit policy_ids / policy_group_ids take precedence.
        """

        if not isinstance(values, dict):
            return values

        values = dict(values)

        # Accept both camelCase and snake_case collection names.
        policies = values.pop("policies", None) or []
        policy_groups = (
            values.pop("policyGroups", None)
            or values.pop("policy_groups", None)
            or []
        )

        def extract_ids(items, camel_key, snake_key):
            identifiers = []

            for item in items:
                if isinstance(item, BaseModel):
                    item = item.model_dump()

                if not isinstance(item, dict):
                    continue

                identifier = item.get(camel_key) or item.get(snake_key)
                enabled = item.get("enabled", True)

                if enabled and identifier:
                    identifiers.append(str(identifier))

            # Preserve order while removing duplicates.
            return list(dict.fromkeys(identifiers))

        # Explicit normalized fields take precedence when supplied.
        if values.get("policy_ids") is None:
            policy_ids = extract_ids(
                policies,
                "policyId",
                "policy_id",
            )
        else:
            policy_ids = [
                str(item)
                for item in values["policy_ids"]
                if item
            ]

        if values.get("policy_group_ids") is None:
            policy_group_ids = extract_ids(
                policy_groups,
                "policyGroupId",
                "policy_group_id",
            )
        else:
            policy_group_ids = [
                str(item)
                for item in values["policy_group_ids"]
                if item
            ]

        values["policy_ids"] = policy_ids or None
        values["policy_group_ids"] = policy_group_ids or None

        return values

class RouterConfig(BaseModel):
    mode: str
    llm: str | None = None

class PipeConfig(BaseModel):
    title: str
    pipe_id: str | None = None
    name: str | None = None
    description: str | None = None
    agents: list[str | list[str]]
    router: RouterConfig | None = None
    memory: str | None = None
    stop_if_goal_not_satisfied: bool = False

class AppConfig(BaseModel):
    app_name: str
    app_type: str
    llm_config: dict[Any, Any] | None = None
    prompt_template: str | None = None
    llm: list[LLM] | None = None
    memory: list[dict] | None = None
    capabilities: list[str] | None = None
    handler_config: list[HandlerConfig] | None = None
    prompt_template_config: list[PromptTemplateConfig] | None = None
    engine_config: list[EngineConfig] | None = None
    agent_config: list[AgentConfig] | None = None
    pipe_config: list[PipeConfig]
    app_auth_token: str | None = None


# ==========================================================
# Embedded Template
# ==========================================================

APP_TEMPLATE = """
{%- for import in imports %}
{{ import }}
{%- endfor %}

{%- if load_dotenv %}
load_dotenv()
{%- endif %}

async def get_{{ pipe_name }}_pipe() -> AgentXPipe:
    # LLM Configuration
    {%- for llm in llms %}
    {{ llm | indent(4)}}
    {%- endfor %}

    # Prompt Templates
    {%- for prompt in prompts %}
    {{ prompt }}
    {%- endfor %}

    # Handlers
    {%- for handler in handlers %}
    {{ handler }}
    {%- endfor %}

    # Engines
    {%- for engine in engines %}
    {{ engine }}
    {%- endfor %}

    # Agents
    {%- for agent in agents %}
    {{ agent }}
    {%- endfor %}

    # Pipe
    {{ pipe }}

    return {{ pipe_name }}

get_pipe = get_{{ pipe_name }}_pipe
"""


# ==========================================================
# Compiler
# ==========================================================

class SuperAgentXCompiler:

    def __init__(self, config: AppConfig):
        self.config = config
        self.imports = []
        self.llms = {}
        self.prompts = {}
        self.handlers = {}
        self.engines = {}
        self.agents = {}
        self.env_vars = {}
        self.pipe = None
        self.pipe_name = None

    # ---------------- LLM ----------------

    def build_llms(self):
        if not self.config.llm:
            return

        for llm in self.config.llm:
            var = to_snake(llm.title)
            llm_config_copy = dict(llm.llm_config)

            llm_type = llm_config_copy.get("llm_type") or llm_config_copy.get("llmType")
            model = llm_config_copy.get("model", "")
            api_key = llm_config_copy.get("api_key") or llm_config_copy.get("apiKey")

            # Detect SuperagentX Gateway using llm_type.
            is_gateway = str(llm_type).lower() in {
                "superagentx-gateway",
                "superagentx_gateway",
            }

            if is_gateway:
                # Do not detect the gateway as a direct LLM provider.
                provider = None

                # Remove gateway metadata from generated runtime config.
                for key in (
                        "gateway_id",
                        "gatewayId",
                        "gateway_name",
                        "gatewayName",
                        "gateway_token",
                        "gatewayToken"
                ):
                    llm_config_copy.pop(key, None)

                # Read Gateway token from environment variable.
                llm_config_copy["api_key"] = (
                    'os.getenv("SUPERAGENTX_GATEWAY_TOKEN")'
                )

                if "import os" not in self.imports:
                    self.imports.append("import os")

            else:
                provider = self.detect_provider(llm.title, str(llm_type), str(model))

            if provider and api_key:
                env_name = f"{provider}_API_KEY"
                self.env_vars[env_name] = api_key
                llm_config_copy["api_key"] = f'os.getenv("{env_name}")'
                llm_config_copy.pop("apiKey", None)

            config_lines = []
            for k, v in llm_config_copy.items():
                if v is None:
                    continue
                if isinstance(v, str) and v.startswith("os.getenv"):
                    config_lines.append(f'"{k}": {v}')
                elif isinstance(v, str):
                    config_lines.append(f'"{k}": "{v}"')
                else:
                    config_lines.append(f'"{k}": {v}')

            block = ",\n    ".join(config_lines)

            self.llms[llm.title] = (
                f"{var}_config = {{\n"
                f"    {block}\n"
                f"}}\n\n"
                f"{var} = LLMClient(llm_config={var}_config)"
            )

        if self.llms:
            self.imports.append("from superagentx.llm import LLMClient")

    def detect_provider(self, title: str, llm_type: str, model: str) -> Optional[str]:
        combined = f"{title} {llm_type} {model}".lower()

        if "gemini" in combined:
            return "GEMINI"
        if "openai" in combined and "azure" not in combined:
            return "OPENAI"
        if "anthropic" in combined or "claude" in combined:
            return "ANTHROPIC"
        if "xai" in combined:
            return "XAI"
        if "huggingface" in combined:
            return "HUGGINGFACE"
        if "openrouter" in combined:
            return "OPENROUTER"
        if "nvidia" in combined or "nim" in combined:
            return "NVIDIA"
        if "azure" in combined:
            return "AZURE"
        if "vertex" in combined:
            return "VERTEX"

        return None

    # ---------------- Prompts ----------------

    def build_prompts(self):
        if not self.config.prompt_template_config:
            return

        for prompt in self.config.prompt_template_config:
            var = to_snake(prompt.title)

            self.prompts[prompt.title] = f"""{var} = PromptTemplate(
        prompt_type={repr(prompt.prompt_type)},
        system_message={repr(prompt.system_message)}
    )
"""

        if self.prompts:
            self.imports.append("from superagentx.prompt import PromptTemplate")

    # ---------------- Handlers ----------------

    def build_handlers(self):
        if not self.config.handler_config:
            return

        for handler in self.config.handler_config:
            var = to_snake(handler.title)

            kwargs = []
            for k, v in (handler.attributes or {}).items():
                if isinstance(v, str) and v in self.llms:
                    kwargs.append(f"{k}={to_snake(v)}")
                elif isinstance(v, str):
                    kwargs.append(f'{k}="{v}"')
                else:
                    kwargs.append(f"{k}={v}")

            self.handlers[handler.title] = f"{var} = {handler.handler_name}({', '.join(kwargs)})"

            self.imports.append(f"from {handler.src_path} import {handler.handler_name}")

    # ---------------- Engines ----------------

    def build_engines(self):
        if not self.config.engine_config:
            return

        for engine in self.config.engine_config:
            var = to_snake(engine.title)

            if engine.prompt_template:
                prompt_template_code = f'PromptTemplate(system_message={repr(engine.prompt_template)})'
            else:
                prompt_template_code = 'PromptTemplate()'

            if engine.engine_type:
                engine_type = engine.engine_type.upper()

                # Task Agent
                if engine_type == EngineType.task.value:
                    _handler = to_snake(engine.handler)
                    self.engines[engine.title] = f"""{var} = TaskEngine(
                           handler={_handler}, instructions={engine.instructions}
                       )"""
                    if engine.task_engine_config:
                        self.engines[engine.title] = f"""{var} = TaskEngine(
                               handler={_handler}, instructions={engine.instructions},
                               **{engine.task_engine_config}
                           )"""
                    if 'from superagentx.task_engine import TaskEngine' not in self.imports:
                        self.imports.append(
                            'from superagentx.task_engine import TaskEngine'
                        )
                # Browser Agent
                elif engine.engine_type == EngineType.browser.value:
                    _llm = to_snake(engine.llm)
                    _prompt_template = to_snake(engine.prompt_template)
                    self.engines[engine.title] = f"""{var} = BrowserEngine(
                           llm={_llm}, prompt_template={prompt_template_code},
                       )"""
                    if engine.browser_engine_config:
                        self.engines[engine.title] = f"""{var} = BrowserEngine(
                               llm={_llm}, prompt_template={_prompt_template},
                               **{engine.browser_engine_config}
                           )"""
                    if 'from superagentx.browser_engine import BrowserEngine' not in self.imports:
                        self.imports.append(
                            'from superagentx.browser_engine import BrowserEngine'
                        )
            else:
                self.engines[engine.title] = f"""{var} = Engine(
                       handler={to_snake(engine.handler)},
                       llm={to_snake(engine.llm)},
                       prompt_template={prompt_template_code},
                       tools={engine.tools},
                       output_parser={engine.output_parser}
                   )"""
                if self.engines:
                    self.imports.append("from superagentx.engine import Engine")

    # ---------------- Agents ----------------

    def build_agents(self):
        if not self.config.agent_config:
            return

        for agent in self.config.agent_config:
            var = to_snake(agent.title)
            engines_list = list_to_snake_obj(agent.engines)

            if agent.prompt_template:
                prompt_template_code = f'PromptTemplate(system_message={repr(agent.prompt_template)})'
            else:
                prompt_template_code = 'PromptTemplate()'

            self.agents[agent.title] = f"""{var} = Agent(
        llm={to_snake(agent.llm)},
        prompt_template={prompt_template_code},
        engines={engines_list},
        goal={repr(agent.goal)},
        tool={to_snake(agent.tool)},
        role={repr(agent.role)},
        agent_id={repr(agent.agent_id)},
        name={repr(agent.name)},
        capabilities={repr(agent.capabilities)},
        policy_ids={repr(agent.policy_ids)},
        policy_group_ids={repr(agent.policy_group_ids)},
        enable_output_review={agent.enable_output_review},      
        description={repr(agent.description)},
        output_format={repr(agent.output_format)},
        max_retry={agent.max_retry}
    )
"""
        if self.agents:
            self.imports.append("from superagentx.agent import Agent")
            self.imports.append("from superagentx.prompt import PromptTemplate")

    # ---------------- Pipe ----------------

    def build_pipe(self):
        if not self.config.pipe_config:
            return

        pipe: PipeConfig = self.config.pipe_config[0]

        if not pipe:
            return

        router = None
        if pipe.router:
            if isinstance(pipe.router.llm, str) and pipe.router.llm in self.llms:
                llm_ref = to_snake(pipe.router.llm)
            else:
                llm_ref = repr(pipe.router.llm)

            router = f'RouterEngine(mode={repr(pipe.router.mode)}, llm={llm_ref})'
            self.imports.append("from superagentx.router.router_engine import RouterEngine")

        self.pipe_name = to_snake(pipe.title)

        agents_list = list_to_snake_obj(pipe.agents)

        self.pipe = f"""{self.pipe_name} = AgentXPipe(
        agents={agents_list},
        memory={pipe.memory or []},
        pipe_id={repr(pipe.pipe_id)},
        name={repr(pipe.name)},
        description={repr(pipe.description)},
        router={router},
        stop_if_goal_not_satisfied={pipe.stop_if_goal_not_satisfied}
    )"""

        self.imports.append("from superagentx.agentxpipe import AgentXPipe")

    # ---------------- ENV FILE (SAFE) ----------------

    def generate_env_file(self, path=".env"):
        if not self.env_vars:
            return

        if os.path.exists(path):
            print(f" {path} already exists. Skipping generation.")
            return

        with open(path, "w") as f:
            for k, v in self.env_vars.items():
                safe_val = v.replace('"', '\\"')
                f.write(f'{k}="{safe_val}"\n')

        print(f" .env generated at {path}")

    # ---------------- Render ----------------

    def render(self):
        self.build_llms()
        self.build_prompts()
        self.build_handlers()
        self.build_engines()
        self.build_agents()
        self.build_pipe()

        load_dotenv = False

        if self.env_vars:
            self.imports.insert(0, "from dotenv import load_dotenv")
            self.imports.insert(1, "import os")
            load_dotenv = True

        env = Environment()
        template = env.from_string(APP_TEMPLATE)
        self.generate_env_file(".env")
        return template.render(
            imports=list(dict.fromkeys(self.imports)),
            pipe_name=self.pipe_name,
            llms=self.llms.values(),
            prompts=self.prompts.values(),
            handlers=self.handlers.values(),
            engines=self.engines.values(),
            agents=self.agents.values(),
            pipe=self.pipe,
            load_dotenv=load_dotenv
        )
