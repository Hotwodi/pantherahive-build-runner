# pantherahive-build-runner

External build-validation runner for PantheraHive's build-verified scaffold lane.

Claims runs parked at `recovery_json.stage='validation_pending'` via
`POST /api/internal/scaffold-claim` (x-internal-key auth), runs
`flutter pub get` -> analyzer-feedback repair loop -> `flutter build web|windows`,
then reports the verified artifact + sha256 digest to
`POST /api/internal/scaffold-report`. The Worker re-assembles from those exact
bytes and finalizes through the normal single-claim path — exactly-once billing
is preserved; the agent never moves credits.

- `scaffold-build-agent.yml` polls every 15min (claim-next: oldest pending run)
  or accepts `workflow_dispatch` with a specific runId.
- Secret required: `PANTHERAHIVE_INTERNAL_KEY` = the Worker's INTERNAL_RUN_KEY.
