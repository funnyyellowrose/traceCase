"""Revalidate observed selectors without treating page content as business authority."""
from app import product_assets as a, workflows as w
from app.models import SurveyCapture


def selectors(plan):
    return {item.parameters.selector for item in plan.assertions
        if item.type in {"page_text", "element_exists"}}


async def validate(session, pid, plan, stage_id, *, environment_id=None, target_role=None):
    required = selectors(plan)
    if not required:
        return
    a.require(bool(stage_id), "SELECTOR_OBSERVATION_REQUIRED")
    task, _ = await w.stage(session, pid, stage_id)
    envelope = w.envelope_for(task)
    a.require(task.role == "design" and envelope.target_role == plan.target_role,
        "SELECTOR_OBSERVATION_SCOPE_MISMATCH")
    if environment_id is not None:
        a.require(envelope.environment_id == environment_id and plan.target_role == target_role,
            "SELECTOR_OBSERVATION_SCOPE_MISMATCH")
    observed = set()
    from app.survey import grant
    for capture_id in envelope.observation_ids:
        capture = await session.get(SurveyCapture, capture_id)
        a.require(capture is not None, "SURVEY_CAPTURE_NOT_FOUND", 404)
        survey_task, _ = await w.stage(session, pid, capture.stage_id)
        survey_envelope = w.envelope_for(survey_task)
        await grant(session, survey_envelope)
        a.require(survey_envelope.environment_id == envelope.environment_id
            and survey_envelope.target_role == plan.target_role, "SELECTOR_OBSERVATION_SCOPE_MISMATCH")
        a.require(capture.sha256 == a.digest(capture.payload), "SURVEY_EVIDENCE_CHANGED")
        observed.update(control["selector"] for control in [*capture.payload.get("controls", []),
            *capture.payload.get("observed_selectors", [])]
            if control.get("selector_source") == "unique_observed_dom_id" and control.get("selector"))
    a.require(required <= observed, "SELECTOR_NOT_IN_OBSERVATION")
