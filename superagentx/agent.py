import asyncio
import json
import logging
import uuid
from json import JSONDecodeError
from typing import Literal, Any

from superagentx.browser_engine import BrowserEngine
from superagentx.constants import SEQUENCE, PARALLEL, APPROVE, DENY, WAITING, COMPLETED
from superagentx.db_store import StorageAdapter
from superagentx.engine import Engine
from superagentx.exceptions import StopSuperAgentX
from superagentx.handler.base import BaseHandler
from superagentx.llm import LLMClient, ChatCompletionParams
from superagentx.policy import policy_client
from superagentx.prompt import PromptTemplate
from superagentx.result import GoalResult
from superagentx.task_engine import TaskEngine
from superagentx.utils.helper import iter_to_aiter, StatusCallback, _maybe_await
from superagentx.utils.observability.span_decorator import agent_span

logger = logging.getLogger(__name__)

_GOAL_PROMPT_TEMPLATE = """Review the given output context and make sure

the following goal is achieved.

Goal: {goal}

Query_Instruction: {query_instruction}

Output_Context : {output_context}

Feedback: {feedback}

Output_Format: {output_format}

Follow the instructions step-by-step carefully and act upon.

Review the Output_Context based on the given Goal with Query_Instruction and set the result in the below mentioned result.

Answer should be based on the given output context. Do not try answer by your own.

Make sure generate the result based on the given output format if provided. 

{result_format}

Always generate the JSON output. Don't include any command lines.
"""

ENGINE_RESULT_FORMAT = """
{{
    reason: Set the reason for result,
    result: Set this based on given output format if output format given. Otherwise set the result as it is.,
    is_goal_satisfied: 'True' if result satisfied based on the given goal. Otherwise set as 'False'. Set only 'True' or 'False' boolean.
}}
"""


class Agent:

    def __init__(
            self,
            *,
            goal: str | None = None,
            role: str | None = None,
            llm: LLMClient | None = None,
            prompt_template: PromptTemplate | None = None,
            agent_id: str | None = None,
            name: str | None = None,
            policies: list[str] | None = None,
            policy_ids: list[str] | None = None,
            policy_group_ids: list[str] | None = None,
            description: str | None = None,
            engines: list[
                         Engine | BrowserEngine | TaskEngine | list[Engine | BrowserEngine | TaskEngine]] | None = None,
            tool: BaseHandler | None = None,
            tool_args: dict[str, Any] | None = None,
            output_format: str | None = None,
            max_retry: int = 5,
            return_engine_result: bool = False,
            capabilities: list[str] | None = None,
            tags: list[str] | None = None
    ):
        """
        Initializes a new Agent instance.

        This constructor configures an agent capable of interacting with a large
        language model (LLM), executing tasks through one or more engines, and
        optionally invoking tools and enforcing governance policies during execution.
        The agent's behavior can be customized via goals, roles, prompt templates,
        and execution controls.

        Args:
            goal: The primary objective the agent is intended to accomplish.
                Used to guide reasoning and task execution.
            role: The role or persona the agent should assume when operating.
                Typically influences prompt construction and behavior.
            llm: The LLM client used to communicate with the underlying large
                language model.
            prompt_template: Template defining the structure and format of prompts
                sent to the LLM.
            agent_id: A unique identifier for the agent. If not provided, a UUID
                may be generated automatically.
            name: A human-readable name for the agent, useful for logging,
                debugging, or display purposes.
            description: Optional descriptive text providing additional context
                about the agent’s purpose or capabilities.
            engines: A list of engines (or nested lists of engines) available to
                the agent for task execution. Engines may support different
                capabilities such as browsing, task orchestration, or tool usage.
            tool: An optional tool handler that can be invoked by the agent when
                no engines are explicitly provided.
            tool_args: Optional arguments passed to the tool handler when invoked.
            output_format: Specifies the desired format of the agent’s output
                (e.g., text, JSON, or a custom schema).
            max_retry: Maximum number of retry attempts for recoverable failures
                during execution. Defaults to 5.
            return_engine_result: Whether to return raw engine execution results
                instead of (or in addition to) post-processed agent output.
        """
        self.role = role
        self.goal = goal
        self.llm = llm
        self.prompt_template = prompt_template
        self.agent_id = agent_id or uuid.uuid4().hex
        self.name = name or f'{self.__str__()}-{self.agent_id}'
        self.description = description
        self.engines: list[
            Engine | BrowserEngine | TaskEngine | list[Engine | BrowserEngine | TaskEngine]] = engines or []
        self.tool = tool
        self.tool_args = tool_args
        self.output_format = output_format
        self.max_retry = max_retry if max_retry >= 1 else 1
        self.return_engine_result = return_engine_result
        self.engine_result_format = ENGINE_RESULT_FORMAT
        self.capabilities = capabilities or []
        self.tags = tags or []

        # `policies` is retained for backwards compatibility only. The Gateway
        # resolves policy definitions from policy IDs / group IDs; full policy
        # definitions must not be sent by the SDK client.
        self.policies = policies or []
        self.policy_ids = policy_ids or []
        self.policy_group_ids = policy_group_ids or []

        if self.return_engine_result:
            self.engine_result_format = """{{ reason: Set the reason for result, is_goal_satisfied: 'True' if result 
            satisfied based on the given goal. Otherwise set as 'False'. Set only 'True' or 'False' boolean. }}"""

    def __str__(self):
        return "Agent"

    def __repr__(self):
        return f"<{self.__str__()}>"

    async def add(
            self,
            *engines: Engine | BrowserEngine | TaskEngine,
            execute_type: Literal['SEQUENCE', 'PARALLEL'] = 'SEQUENCE'
    ) -> None:
        """
        Adds one or more Engine instances to the current context for processing.

        This method allows the user to include multiple engines that will be used
        for execution based on the specified execution type. The `execute_type`
        parameter determines how the engines will be run: either in a sequence,
        where each engine runs one after the other, or in parallel, where all
        specified engines run concurrently.

        Args:
            engines: One or more Engine instances to be added to the context.
                This allows for flexibility in processing and task execution based on different capabilities
                or configurations.
            execute_type: The method of execution of the engines.
                - 'SEQUENCE': Engines are executed one after the other,
                  waiting for each to complete before starting the next.
                - 'PARALLEL': All specified engines are run concurrently.
                Default is 'SEQUENCE'.

        Returns:
            None
        """
        if execute_type == SEQUENCE:
            self.engines += engines
            logger.debug(
                f'Engine(s) added as {SEQUENCE} : '
                f'{",".join([str(_engine) for _engine in engines])}'
            )
        else:
            self.engines.append(list(engines))
            logger.debug(
                f'Engines added as {PARALLEL} : '
                f'{",".join([str(_engine) for _engine in engines])}'
            )

    async def _verify_goal(
            self,
            *,
            query_instruction: Any,
            results: list[Any],
            old_memory: str | None = None,
            pipe_id: str | None = None,
            status_callback: StatusCallback | None = None,
            execution_id: str | None = None,
    ) -> GoalResult | None:
        if old_memory:
            results = f"output_context:\n{old_memory}\n\n{results}"
            logger.debug(
                f'Updated Output Context with old memory : {results}'
            )

        # Convert structured query into JSON string for LLM prompt
        if isinstance(query_instruction, (dict, list)):
            query_instruction_text = json.dumps(
                query_instruction,
                ensure_ascii=False,
                default=str
            )
        else:
            query_instruction_text = str(query_instruction)


        #Convert structured query into JSON string for LLM prompt
        if isinstance(query_instruction, (dict, list)):
            query_instruction_text = json.dumps(
                query_instruction,
                ensure_ascii=False,
                default=str
            )
        else:
            query_instruction_text = str(query_instruction)

        prompt_message = await self.prompt_template.get_messages(
            input_prompt=_GOAL_PROMPT_TEMPLATE,
            goal=self.goal,
            query_instruction=query_instruction_text,
            output_context=results,
            feedback="",
            output_format=self.output_format or "",
            result_format=self.engine_result_format
        )

        chat_completion_params = ChatCompletionParams(
            messages=prompt_message
        )

        messages = await self.llm.achat_completion(
            chat_completion_params=chat_completion_params,
            execution_id=execution_id,
        )

        if status_callback:
            usage = getattr(messages, "usage", None)
            if hasattr(usage, "model_dump"):
                usage = usage.model_dump()
            elif usage is not None and not isinstance(usage, (dict, list, str, int, float, bool)):
                usage = str(usage)

            await _maybe_await(status_callback(
                event="agent_verify_goal_usage",
                pipe_id=pipe_id,
                agent_id=self.agent_id,
                agent=self.name,
                query=query_instruction,
                usage=usage
            ))

        if messages and messages.choices:
            for choice in messages.choices:
                if choice and choice.message:
                    _res = choice.message.content or ''
                    _res = _res.replace('```json', '').replace('```', '')
                    try:
                        __res = json.loads(_res)
                        return GoalResult(
                            name=self.name,
                            agent_id=self.agent_id,
                            **__res
                        )
                    except JSONDecodeError as ex:
                        _msg = f'Cannot verify goal!\n{ex}'
                        logger.warning(_msg)
                        return GoalResult(
                            name=self.name,
                            agent_id=self.agent_id,
                            content=_res,
                            error=_msg
                        )
            return None

        return GoalResult(
            name=self.name,
            agent_id=self.agent_id,
            error='No results found!',
            is_goal_satisfied=False
        )

    async def _execute(
            self,
            query_instruction: Any,
            pre_result: str | None = None,
            previous_agent_result: Any = None,
            old_memory: list[dict] | None = None,
            verify_goal: bool = True,
            pipe_id: str | None = None,
            storage: StorageAdapter = None,
            conversation_id: str | None = None,
            status_callback: StatusCallback | None = None,
            execution_id: str | None = None,
    ) -> GoalResult:
        results = []
        params = {
            "input_prompt": query_instruction,
            "pre_result": pre_result,
            "previous_agent_result": previous_agent_result,
            "old_memory": old_memory,
            "pipe_id": pipe_id,
            "agent_id": self.agent_id,
            "agent_name": self.name,
            "storage": storage,
            "status_callback": status_callback,
            "execution_id": execution_id,
        }

        if not self.engines and self.tool:
            logger.debug('Engine(s) is empty')
            engine = Engine(
                handler=self.tool,
                llm=self.llm,
                prompt_template=self.prompt_template
            )
            await self.add(engine)

        if conversation_id:
            params["conversation_id"] = conversation_id
        async for _engines in iter_to_aiter(self.engines):
            if isinstance(_engines, list):
                logger.debug(
                    f'Engine(s) are executing : '
                    f'{",".join([str(_engine) for _engine in _engines])}'
                )

                _res = await asyncio.gather(
                    *[
                        _engine.start(**params)
                        async for _engine in iter_to_aiter(_engines)
                    ]
                )
                logger.debug(f'Engine(s) results : {_res}')
            else:
                logger.debug(f'Engine is executing : {_engines}')
                _res = await _engines.start(**params)
                logger.debug(f'Engine result : {_res}')
            results.append(_res)

        logger.debug(f'Verifying agent goal `{verify_goal}`')

        if verify_goal:
            final_result = await self._verify_goal(
                results=results,
                query_instruction=query_instruction,
                old_memory=old_memory,
                pipe_id=pipe_id,
                status_callback=status_callback,
                execution_id=execution_id,
            )

            logger.debug(
                f"Final Goal Result :\n{final_result.model_dump()}"
            )

            if self.return_engine_result:
                final_result.engine_result = results
            return final_result
        else:
            engine_result = None

            if self.return_engine_result:
                engine_result = results

            return GoalResult(
                name=self.name,
                agent_id=self.agent_id,
                result=results,
                content=results,
                verify_goal=False,
                is_goal_satisfied=None,
                engine_result=engine_result
            )


    def to_dict(self):
        return {
            # "id": self.agent_id,
            "name": self.name,
            "description": self.description,
            "capabilities": self.capabilities,
            "tags": self.tags,
        }

    async def _authorize(
            self,
            *,
            query_instruction: Any,
            pipe_id: str | None = None,
            conversation_id: str | None = None,
            previous_agent_result: Any = None,
            execution_id: str | None = None,

    ):
        """
        Authorize agent input through the Governance Gateway.

        Only policy IDs and policy group IDs are sent. Full policy
        definitions are resolved by the Gateway using the authenticated
        gateway configuration.
        """
        if not self.policy_ids and not self.policy_group_ids:
            if self.policies:
                raise ValueError(
                    "Agent policies must be configured using policy_ids or "
                    "policy_group_ids. Full policy definitions are not accepted "
                    "by the Governance Gateway SDK."
                )
            return None

        principal = {
            "id": self.name,
            "role": "AGENT",
        }

        metadata = self.to_dict()
        metadata["evaluation_stage"] = "input"
        metadata["input"] = {
            "query": query_instruction,
        }

        if pipe_id is not None:
            metadata["pipe_id"] = pipe_id

        if conversation_id is not None:
            metadata["conversation_id"] = conversation_id

        if previous_agent_result is not None:
            previous_agent = (
                previous_agent_result.model_dump()
                if hasattr(previous_agent_result, "model_dump")
                else previous_agent_result
                if isinstance(previous_agent_result, dict)
                else {"result": previous_agent_result}
            )

            metadata["previous_agent_result"] = previous_agent

        request = {
            "source": {
                "type": "agent",
                "id": self.agent_id,
                "metadata": metadata,
            },
            "principal": principal,
            "query": query_instruction,
            "policy_ids": self.policy_ids,
            "policy_group_ids": self.policy_group_ids,
            "execution_id": execution_id,
        }

        logger.info(
            "========== AGENT INPUT POLICY PAYLOAD ==========\n%s",
            json.dumps(request, indent=2, default=str),
        )

        decision = await policy_client.evaluate(request)

        decision_name = self._policy_response_value(
            decision, "decision"
        )

        reason = self._policy_response_value(
            decision, "reason"
        )

        logger.info(
            "Policy decision for agent=%s: %s",
            self.name,
            decision_name,
        )

        if decision_name == DENY:
            raise PermissionError(
                reason or "Agent execution denied by policy."
            )

        return decision

    @staticmethod
    def _policy_response_value(
        response: Any,
        key: str,
        default: Any = None
    ) -> Any:
        """Read a value from a dictionary or response object."""
        if isinstance(response, dict):
            return response.get(key, default)

        return getattr(response, key, default)

    @staticmethod
    def _serialize_policy_output(value: Any) -> Any:
        """Convert agent output into JSON-serializable data."""
        if hasattr(value, "model_dump"):
            try:
                return value.model_dump(mode="json")
            except TypeError:
                return value.model_dump()

        if isinstance(
            value,
            (dict, list, str, int, float, bool)
        ) or value is None:
            return value

        return {"result": str(value)}

    async def _review_output(
        self,
        *,
        query_instruction: Any,
        goal_result: GoalResult,
        pipe_id: str | None = None,
        conversation_id: str | None = None,
        previous_agent_result: Any = None,
        execution_id: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Review the final agent output using the Gateway's output stage.
        """

        if not self.policy_ids and not self.policy_group_ids:
            return None

        output_data = self._serialize_policy_output(goal_result)

        metadata = self.to_dict()

        metadata.update({
            "evaluation_stage": "output",
            "input": {
                "query": query_instruction,
            },
            "output": output_data,
        })

        if pipe_id is not None:
            metadata["pipe_id"] = pipe_id

        if conversation_id is not None:
            metadata["conversation_id"] = conversation_id

        if previous_agent_result is not None:
            metadata["previous_agent_result"] = (
                self._serialize_policy_output(
                    previous_agent_result
                )
            )

        request = {
            "source": {
                "type": "agent",
                "id": self.agent_id,
                "metadata": metadata,
            },
            "principal": {
                "id": self.name,
                "role": "AGENT",
            },
            "query": json.dumps(
                output_data,
                ensure_ascii=False,
                default=str
            ),
            "policy_ids": self.policy_ids,
            "policy_group_ids": self.policy_group_ids,
            "execution_id": execution_id,
        }

        logger.info(
            "========== AGENT OUTPUT REVIEW PAYLOAD ==========\n%s",
            json.dumps(request, indent=2, default=str),
        )

        decision = await policy_client.evaluate(request)

        decision_name = self._policy_response_value(
            decision,
            "decision"
        )

        allowed = self._policy_response_value(
            decision,
            "allowed"
        )

        approval_required = bool(
            self._policy_response_value(
                decision,
                "approval_required",
                False
            )
        )

        reason = self._policy_response_value(
            decision,
            "reason"
        )

        logger.info(
            "Output policy decision for agent=%s: "
            "decision=%s allowed=%s approval_required=%s",
            self.name,
            decision_name,
            allowed,
            approval_required,
        )

        # The Gateway's explicit `allowed` field is authoritative.
        # An explicit allow takes precedence over an inconsistent
        # approval flag.
        if allowed is True:
            return decision

        if approval_required or decision_name == APPROVE:
            # Console approval has been removed. The DAG/Controller must
            # convert this state into an external approval checkpoint.
            # Fail closed so an unapproved output is never returned.
            waiting_result = GoalResult(
                name=self.name,
                agent_id=self.agent_id,
                content=goal_result.content,
                result=goal_result.result,
                engine_result=goal_result.engine_result,
                is_goal_satisfied=goal_result.is_goal_satisfied,
                approved_status=WAITING,
            )
            raise StopSuperAgentX(
                message=(
                    "Agent output requires external governance approval. "
                    "Console approval is disabled; the DAG must checkpoint "
                    "this output and wait for Controller/UI approval. "
                    f"Reason: {reason or 'Approval required'}"
                ),
                goal_result=waiting_result,
            )

        if allowed is False or decision_name == DENY:
            raise PermissionError(
                reason or "Agent output denied by governance policy."
            )

        return decision


    @agent_span
    async def execute(
            self,
            *,
            query_instruction: Any,
            pipe_id: str | None = None,
            pre_result: str | None = None,
            previous_agent_result: Any = None,
            old_memory: list[dict] | None = None,
            verify_goal: bool = True,
            stop_if_goal_not_satisfied: bool = False,
            conversation_id: str | None = None,
            storage: StorageAdapter = None,
            status_callback: StatusCallback | None = None,
            approval_granted: bool = False,
            policy_authorized: bool = False,
            execution_id: str | None = None,
    ) -> GoalResult | None:
        """
        Executes the specified query instruction to achieve a defined goal.

        This method processes the query_instruction, potentially utilizing
        pre-existing results provided through pre_result.

        Args:
            query_instruction: Instruction defining the agent's goal.
            pre_result: Optional pre-computed result.
            previous_agent_result: Previous agent's result.
            pipe_id: Pipe interface execution ID.
            old_memory: Previous context of the user's instruction.
            verify_goal: Enable or disable goal verification.
            stop_if_goal_not_satisfied: Stop when the goal is not satisfied.
            conversation_id: Unique conversation identifier.
            storage: Storage adapter for workflow state.
            status_callback: Callback for execution status updates.
            approval_granted: Whether human approval was already granted.
            policy_authorized: Whether the DAG already authorized this agent.

        Returns:
            GoalResult | None
        """

        _goal_result = None
        approval_required = False
        policy_decision = None
        output_authorized = False
        output_approval_pending = False

        # Engine callbacks can contain raw LLM/tool outputs. Keep those
        # payloads private until the output policy has explicitly allowed
        # the final GoalResult. The DAG still receives the pending output
        # through StopSuperAgentX.goal_result and stores it in its checkpoint.
        original_status_callback = status_callback

        def _redact_unapproved_payload(value: Any) -> Any:
            sensitive_keys = {
                "messages",
                "goal_result",
                "result",
                "content",
                "output",
                "response",
                "engine_result",
            }
            if isinstance(value, dict):
                return {
                    key: _redact_unapproved_payload(item)
                    for key, item in value.items()
                    if key not in sensitive_keys
                }
            if isinstance(value, list):
                return [_redact_unapproved_payload(item) for item in value]
            if isinstance(value, tuple):
                return tuple(_redact_unapproved_payload(item) for item in value)
            return value

        if original_status_callback:
            async def _filtered_status_callback(**event_data: Any) -> Any:
                # Do not expose intermediate model/tool output through status
                # events. Once output policy allows the final result, normal
                # completion events may carry that approved result.
                if not output_authorized:
                    event_data = _redact_unapproved_payload(event_data)
                return await _maybe_await(original_status_callback(**event_data))

            status_callback = _filtered_status_callback

        try:
            if not self.llm:
                verify_goal = False

            # --------------------------------------------------
            # INPUT POLICY AUTHORIZATION
            # --------------------------------------------------

            if not approval_granted and not policy_authorized:
                policy_decision = await self._authorize(
                    query_instruction=query_instruction,
                    pipe_id=pipe_id,
                    conversation_id=conversation_id,
                    previous_agent_result=previous_agent_result,
                    execution_id=execution_id,
                )

            elif approval_granted:
                logger.info(
                    "Skipping policy re-authorization for agent=%s "
                    "because approval_granted=True",
                    self.name,
                )

            elif policy_authorized:
                logger.info(
                    "Skipping policy re-authorization for agent=%s "
                    "because the DAG already authorized it",
                    self.name,
                )

            decision_name = self._policy_response_value(
                policy_decision,
                "decision"
            )

            policy_requires_approval = (
                policy_decision is not None
                and decision_name == APPROVE
            )

            approval_required = (
                not approval_granted
                and policy_requires_approval
            )

            # --------------------------------------------------
            # EXTERNAL INPUT APPROVAL
            # --------------------------------------------------
            # Input approval is orchestrated by AgentXDag before this
            # method is called. If a direct Agent invocation receives an
            # APPROVE decision, do not fall back to terminal input.
            if approval_required:
                waiting_result = GoalResult(
                    name=self.name,
                    agent_id=self.agent_id,
                    content="Waiting for external input approval",
                    is_goal_satisfied=False,
                    approved_status=WAITING,
                )
                raise StopSuperAgentX(
                    message=(
                        "Agent input requires external governance approval. "
                        "Console approval is disabled; use the DAG checkpoint "
                        "and Controller/UI approval flow."
                    ),
                    goal_result=waiting_result,
                )

            # --------------------------------------------------
            # EXECUTION START CALLBACK
            # --------------------------------------------------

            if status_callback:
                await _maybe_await(status_callback(
                    event="agent_execute_start",
                    pipe_id=pipe_id,
                    agent_id=self.agent_id,
                    agent=self.name,
                    query=query_instruction,
                    conversation_id=conversation_id
                ))

            # --------------------------------------------------
            # AGENT EXECUTION LOOP
            # --------------------------------------------------
            for retry in range(1, self.max_retry + 1):
                try:
                    if status_callback:
                        await _maybe_await(status_callback(
                            event="agent_execute",
                            pipe_id=pipe_id,
                            agent_id=self.agent_id,
                            agent=self.name,
                            retry=retry,
                            conversation_id=conversation_id
                        ))

                    _goal_result = await self._execute(
                        query_instruction=query_instruction,
                        pre_result=pre_result,
                        previous_agent_result=previous_agent_result,
                        old_memory=old_memory,
                        pipe_id=pipe_id,
                        verify_goal=verify_goal,
                        storage=storage,
                        conversation_id=conversation_id,
                        status_callback=status_callback,
                        execution_id=execution_id,
                    )

                    # A goal that is not satisfied may be retried. Do not
                    # evaluate output policy for intermediate results.
                    if (
                        verify_goal
                        and _goal_result is not None
                        and not _goal_result.is_goal_satisfied
                    ):
                        if status_callback:
                            await _maybe_await(status_callback(
                                event="agent_iteration_complete",
                                pipe_id=pipe_id,
                                agent_id=self.agent_id,
                                agent=self.name,
                                retry=retry,
                                conversation_id=conversation_id
                            ))

                        if stop_if_goal_not_satisfied:
                            raise StopSuperAgentX(
                                message=(
                                    "Goal not satisfied. Stopping execution."
                                ),
                                goal_result=_goal_result
                            )
                        continue

                    break

                except StopSuperAgentX:
                    raise

                except PermissionError:
                    # Governance denial is final and must never be retried.
                    raise

                except Exception as e:
                    logger.exception(
                        "Agent `%s` failed on retry %s: %s",
                        self.name,
                        retry,
                        e,
                    )

                    if storage:
                        await storage.mark_agent_completed(
                            pipe_id=pipe_id,
                            agent_id=self.agent_id,
                            agent_name=self.name,
                            input_content=query_instruction,
                            goal_result=_goal_result,
                            status="ERROR"
                        )

                    if status_callback:
                        await _maybe_await(status_callback(
                            event="agent_execute_error",
                            pipe_id=pipe_id,
                            agent_id=self.agent_id,
                            agent=self.name,
                            retry=retry,
                            error=str(e),
                            conversation_id=conversation_id
                        ))

            # --------------------------------------------------
            # SINGLE OUTPUT POLICY REVIEW
            # --------------------------------------------------
            # This is deliberately outside the retry loop. A generated
            # output is reviewed once, after execution/goal verification
            # has finished. Approval-required raises StopSuperAgentX and
            # cannot fall through into another review attempt.
            if _goal_result is not None and (
                not verify_goal or _goal_result.is_goal_satisfied
            ):
                try:
                    await self._review_output(
                        query_instruction=query_instruction,
                        goal_result=_goal_result,
                        pipe_id=pipe_id,
                        conversation_id=conversation_id,
                        previous_agent_result=previous_agent_result,
                        execution_id=execution_id,
                    )
                except StopSuperAgentX:
                    # This signal represents a pending external approval.
                    # Do not emit result-bearing completion callbacks from
                    # finally; the DAG will checkpoint this exact result.
                    output_approval_pending = True
                    raise

                # _review_output returns successfully only when the output
                # is allowed (or no output policy is configured).
                output_authorized = True

                if storage:
                    await storage.mark_agent_completed(
                        pipe_id=pipe_id,
                        agent_id=self.agent_id,
                        agent_name=self.name,
                        input_content=query_instruction,
                        goal_result=_goal_result,
                        status=COMPLETED
                    )

                if status_callback:
                    await _maybe_await(status_callback(
                        event="agent_iteration_complete",
                        pipe_id=pipe_id,
                        agent_id=self.agent_id,
                        agent=self.name,
                        retry=retry if 'retry' in locals() else 1,
                        goal_result=_goal_result,
                        conversation_id=conversation_id
                    ))

                if status_callback:
                    await _maybe_await(status_callback(
                        event="agent_goal_satisfied",
                        pipe_id=pipe_id,
                        agent_id=self.agent_id,
                        agent=self.name,
                        goal_result=_goal_result,
                        conversation_id=conversation_id
                    ))

            return _goal_result

        finally:

            # --------------------------------------------------
            # EXECUTION COMPLETE CALLBACK
            # --------------------------------------------------

            if status_callback and output_authorized and not output_approval_pending:
                try:
                    await _maybe_await(status_callback(
                        event="agent_execute_complete",
                        pipe_id=pipe_id,
                        agent_id=self.agent_id,
                        agent=self.name,
                        goal_result=_goal_result,
                        conversation_id=conversation_id
                    ))

                except Exception as cb_ex:
                    logger.error(
                        "Failed to send agent_execute_complete: %s",
                        cb_ex,
                    )

