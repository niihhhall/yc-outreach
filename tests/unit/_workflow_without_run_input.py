"""Not a test module: importing it must fail (see test_temporal_contract). A workflow whose
@workflow.run drops the @workflow.init input, which the SDK refuses at @workflow.defn."""

from __future__ import annotations

from temporalio import workflow

from outreach.workflows.contract import FounderSequenceInput


@workflow.defn(name="founder_sequence_without_run_input")
class WithoutRunInput:
    @workflow.init
    def __init__(self, inp: FounderSequenceInput) -> None:
        self.inp = inp

    @workflow.run
    async def run(self) -> None:
        return None
