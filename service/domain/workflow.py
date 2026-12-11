"""Expose publication, integrity checking, and contextual reading-room actions."""
from . import identification, intake, locator, projection, semantics, verify


def configure(db):
    intake.setup(db)
    projection.setup(db)
    verify.setup(db)
    locator.setup(db)
    identification.setup(db)


ACTIONS = {
    'stage-kiln-fault-sheet': intake.stage,
    'publish-kiln-vocabulary': projection.project,
    'resolve-kiln-fault': locator.search,
    'check-firing-clause-overlaps': verify.run,
    'record-kiln-rewrite': locator.keep,
    'show-kiln-phase-vocabulary': semantics.phase_vocabulary,
    'preview-firing-contexts': semantics.thermo_clause_preview,
    'source-rejections': intake.rejection_report,
    'read-source-line': intake.line_at,
    'delivery-manifest': intake.manifest,
    'restore-publication': projection.restore,
    'preview-source-correction': projection.preview,
    'publication-omissions': projection.omissions,
    'source-history': projection.timeline,
    'publication-coverage': projection.coverage_by_edition,
    'browse-source-scope': locator.browse,
    'read-reading-trace': locator.trace_details,
    'replay-reading-trace': locator.replay,
    'review-reading-trace': locator.review,
    'compare-lookup-window': locator.lookup_window,
    'open-reading-traces': locator.open_traces,
    'read-integrity-report': verify.inspect,
    'compare-integrity-reports': verify.compare,
    'list-integrity-reports': verify.listings,
    'open-repair-case': verify.open_case,
    'resolve-repair-case': verify.finish_case,
    'track-recurring-findings': verify.recurring_issues,
    'open-identification-sheet': identification.open_action,
    'read-identification-sheet': identification.read_action,
    'record-sample-check': identification.record_check,
    'issue-sample-pieces': identification.issue_pieces,
    'stage-retained-sample': identification.stage_sample,
    'read-retained-sample': identification.read_sample,
    # Aliases keep the reading-room vocabulary discoverable without a second implementation.
    'record-sample-reading': identification.record_check,
    'draw-retained-pieces': identification.issue_pieces,
    'draw-sample-pieces': identification.issue_pieces,
    'stage-sample-lot': identification.stage_sample,
    'read-sample-lot': identification.read_sample,
}

REPLAY_ACTIONS = set()
