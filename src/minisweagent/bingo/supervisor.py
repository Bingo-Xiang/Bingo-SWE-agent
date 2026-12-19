"""Opt-in Bingo adapters. Keep the interactive loop and tool confirmation intact."""

from minisweagent.bingo.delegation import TOOLS, ApplyIntegration, DelegateRequest, Integrate, Replan, Review
from minisweagent.bingo.scheduler import RunScheduler
from minisweagent.bingo.tools import BingoEnvironment, BingoModel
from minisweagent.exceptions import FormatError, InterruptAgentFlow


class SupervisorModel(BingoModel):
    additional_tools = BingoModel.additional_tools | TOOLS

    def __init__(self, scheduler: RunScheduler, **kwargs):
        if scheduler.config.write_roots:
            self.additional_tools = (
                TOOLS
                | BingoModel.additional_tools
                | {"integrate_tasks": Integrate, "apply_integration": ApplyIntegration}
            )
        super().__init__(**kwargs)
        self.scheduler = scheduler
        self.instructions = 0

    def query(self, messages: list[dict], **kwargs) -> dict:
        run = self.scheduler
        run.ensure_open()
        updates = [m["content"] for m in messages if m.get("extra", {}).get("interrupt_type") == "UserNewTask"]
        with run.condition:
            if len(updates) > self.instructions:
                run.cancel_children()
                run.goal += "\n" + "\n".join(updates[self.instructions :])
                self.instructions = len(updates)
            if run.cost_limit and run.spent >= run.cost_limit:
                raise InterruptAgentFlow(
                    {
                        "role": "exit",
                        "content": "LimitsExceeded",
                        "extra": {"exit_status": "LimitsExceeded", "submission": ""},
                    }
                )
        try:
            message = super().query(messages, **kwargs)
        except FormatError as error:
            with run.condition:
                run.spent += error.messages[0].get("extra", {}).get("cost", 0)
                run.checkpoint()
            raise
        with run.condition:
            run.spent += message["extra"]["cost"]
            run.checkpoint()
        return message


class SupervisorEnvironment(BingoEnvironment):
    def __init__(self, base: BingoEnvironment, scheduler: RunScheduler):
        super().__init__(base.shell, base.web, base.browser)
        self.scheduler = scheduler

    def execute_tool(self, name: str, args: dict):
        run = self.scheduler
        if name == "delegate_task":
            return run.submit(DelegateRequest.model_validate(args))
        if name == "replan_tasks":
            return run.replan(Replan.model_validate(args))
        if name == "review_task":
            return run.review(Review.model_validate(args))
        if name == "task_status":
            return run.status(**args)
        if name == "wait_task":
            return run.wait(**args)
        if name == "cancel_task":
            return run.cancel(**args)
        if name == "retry_task":
            return run.retry(**args)
        if name == "integrate_tasks":
            return run.integrate()
        if name == "apply_integration":
            return run.apply(**args)
        return super().execute_tool(name, args)
