"""Replay the actual Actions scripts against in-memory GitHub fixtures."""
import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1] / ".github" / "workflows"
OPS = yaml.safe_load((ROOT / "repository-operations.yml").read_text())
CI = yaml.safe_load((ROOT / "continuous-testing.yml").read_text())


def replay(job, fixture, **env):
    code = OPS["jobs"][job]["steps"][0]["with"]["script"]
    result = subprocess.run(
        ["node", "-e", fixture.replace("/*JOB*/", code)],
        check=True, capture_output=True, text=True, env={"PATH": os.environ["PATH"], **env},
    )
    return json.loads(result.stdout)


def test_privileges_and_callers():
    assert OPS["permissions"] == {}
    assert OPS["jobs"]["clock"]["permissions"] == {"actions": "read"}
    assert OPS["jobs"]["checks"]["permissions"] == CI["permissions"] == {"contents": "read"}
    assert OPS["jobs"]["checks"]["uses"] == "./.github/workflows/continuous-testing.yml"
    assert "workflow_call" in CI[True] and "schedule" not in CI[True]
    assert [item["cron"] for item in OPS[True]["schedule"]] == ["7,37 * * * *", "22,52 * * * *"]
    assert OPS["concurrency"]["cancel-in-progress"] is False
    assert OPS[True]["workflow_run"]["branches"] == ["main"]
    assert "Diagnose Production" in OPS[True]["workflow_run"]["workflows"]
    writer = OPS["jobs"]["notify"]
    assert writer["permissions"] == {"issues": "write"}
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in writer["if"]
    assert "github.event.workflow_run.event != 'pull_request'" in writer["if"]
    assert "github.ref == 'refs/heads/main'" in writer["if"]
    assert len(writer["steps"]) == 1
    assert writer["steps"][0]["uses"].startswith("actions/github-script@")
    for word in ("secrets.", "test-output.txt", "checkout@", "download-artifact@"):
        assert word not in str(writer)
    assert "issues: write" not in (ROOT / "continuous-testing.yml").read_text()


CLOCK = """
const result = {};
const context = {repo: {owner:'owner',repo:'repo'},runId:100};
const core = {setOutput:(k,v)=>result[k]=v,info:()=>{}};
const history = JSON.parse(process.env.HISTORY);
Date.now = () => Date.parse('2026-12-13T04:22:00Z');
const actions = {
  listWorkflowRuns:async args=>{
    if(args.branch!=='main'||args.event!=='schedule') throw Error('bad filter');
    return {data:{workflow_runs:[{id:100},...history.map((row,id)=>({id,conclusion:row[1]}))]}};
  },
  listJobsForWorkflowRun:async ({run_id})=>{
    const [time,conclusion]=history[run_id];
    return {data:{jobs:[{name:'clock'}, {name:'checks / Run Tests',started_at:time,conclusion}]}};
  }
};
const github = {rest:{actions}};
(async()=>{ /*JOB*/ })().then(()=>console.log(JSON.stringify(result)));
"""


@pytest.mark.parametrize("history,due,gap", [
    ([], True, False),
    ([["2026-12-13T04:07Z", "success"]], False, False),
    ([["2026-12-13T04:00Z", "failure"]], False, False),
    ([["2026-12-13T03:59Z", "success"]], True, False),
    ([["2026-12-13T04:07Z", "cancelled"]], True, False),
    ([["2026-12-13T04:08Z", "skipped"], ["2026-12-13T03:17Z", "success"]], True, True),
    ([["invalid", "success"]] * 3, True, True),
])
def test_select_one_actual_run_per_slot_and_detect_gaps(history, due, gap):
    result = replay("clock", CLOCK, HISTORY=json.dumps(history), EXPIRES_AT="2027-03-13T02:19:12Z")
    elapsed = result.pop("elapsed")
    assert result == {"due": due, "gap": gap, "expiry": False}
    if gap:
        assert elapsed == (-1 if history[0][0] == "invalid" else 65)
    elif not history or history[0][1] == "cancelled":
        assert elapsed == -1
    else:
        assert 0 <= elapsed < 65


@pytest.mark.parametrize("date", ["", "bad", "2026-12-27T04:22:00Z", "2026-12-12T04:22:00Z"])
def test_expiry_warns_even_if_missing_or_invalid(date):
    assert replay("clock", CLOCK, HISTORY="[]", EXPIRES_AT=date)["expiry"]


ISSUES = """
const bot={login:'github-actions[bot]'};
const source=process.env.SOURCE ? {id:99,name:process.env.SOURCE} : null;
const context={repo:{owner:'org',repo:'repo'},runId:123,eventName:process.env.EVENT,
  payload:{workflow_run:source,untrusted:'DO NOT PUBLISH'}};
const core={info:()=>{}};
const db=[];
let hidden=Number(process.env.HIDDEN || 0);
const setTimeout=(fn,ms)=>{ fn() };
const api={
  listForRepo:()=>{},
  create:async ({title,body})=>{
    const issue={title,body,user:bot,number:db.length+1,state:'open'};
    db.push(issue); return {data:issue};
  },
  update:async ({issue_number,...fields})=>{
    if(!db[issue_number-1]) throw Error('touched unrelated issue');
    const row=db[issue_number-1];
    if(fields.body) row.refreshes=(row.refreshes||0)+1;
    Object.assign(row,fields);
  }
};
const github={rest:{issues:api},paginate:{iterator:async function* (){
  const title='[Operations] Deployment diagnostics failed';
  const body='<!-- repository-operations-v1 -->';
  yield {data:[{number:999,title,body,user:{login:'other'}},
               {number:998,title,body,user:bot,pull_request:{}},
               {number:997,title,body:'unrelated',user:bot}]};
  yield {data:db.length && hidden-- > 0 ? [] : db};
}}};
async function run(){ /*JOB*/ }
(async()=>{await run();if(process.env.EVENT!=='workflow_dispatch') await run();
  console.log(JSON.stringify(db))})().catch(e=>{
    if(process.env.EXPECT_DELAY_ERROR!=='true') throw e;
    console.log(JSON.stringify({error:e.message,db}));
  });
"""


@pytest.mark.parametrize("source", ["Continuous Testing", "Diagnose Production", "Deploy to Oracle Cloud"])
def test_repeated_failure_only_updates_own_issue(source):
    issues = replay("notify", ISSUES, EVENT="workflow_run", SOURCE=source)
    assert len(issues) == 1
    assert "/actions/runs/99" in issues[0]["body"]
    assert "DO NOT PUBLISH" not in str(issues)


def test_schedule_signals_are_independent_and_delivery_test_closes_only_its_issue():
    issues = replay("notify", ISSUES, EVENT="schedule", CLOCK_RESULT="success",
                    CHECKS_RESULT="failure", DUE="true", GAP="true", ELAPSED="72", EXPIRY="true")
    assert sum("72 minutes" in item["body"] for item in issues) == 1
    assert len(issues) == len({x["title"] for x in issues}) == 3
    drill = replay("notify", ISSUES, EVENT="workflow_dispatch")
    assert len(drill) == 1 and drill[0]["state"] == "closed"


@pytest.mark.parametrize("event,frontend,appearance,health,ok", [
    ("schedule", "skipped", "success", "success", True),
    ("schedule", "skipped", "success", "failure", False),
    ("schedule", "skipped", "success", "skipped", False),
    ("pull_request", "success", "skipped", "skipped", True),
    ("push", "failure", "skipped", "skipped", False),
    ("workflow_dispatch", "success", "skipped", "skipped", True),
])
def test_required_jobs(event, frontend, appearance, health, ok):
    step = CI["jobs"]["summary"]["steps"][0]
    run = subprocess.run(["bash", "-ec", step["run"]], capture_output=True, env={
        "EVENT_NAME": event, "FRONTEND_RESULT": frontend, "JOURNEY_RESULT": frontend, "APPEARANCE_RESULT": appearance,
        "HEALTH_RESULT": health, "BACKEND_RESULT": "success", "DATABASE_RESULT": "success",
    })
    assert (run.returncode == 0) is ok


@pytest.mark.parametrize("payload,exit_code,ok", [
    ('{"status":"ok"}', 0, True),
    ('{"status":"processing_unavailable"}', 0, False),
    ('{"status":"ok"}', 22, False),
    ('', 0, False),
    ('{}\n{"status":"ok"}', 0, False),
    ('malformed', 0, False),
])
def test_health_step_is_fail_closed_without_network(payload, exit_code, ok):
    script = CI["jobs"]["health-check"]["steps"][0]["run"]
    fake = 'curl() { printf "%s" "$FIXTURE"; return "$EXIT_CODE"; }\n'
    run = subprocess.run(["bash", "-eo", "pipefail", "-c", fake + script], capture_output=True,
                         env={"PATH": os.environ["PATH"], "FIXTURE": payload, "EXIT_CODE": str(exit_code),
                              "DEFAULT_DEPLOY_URL": "https://invalid.example"})
    assert (run.returncode == 0) is ok


def test_new_issue_is_rediscovered_even_if_first_list_is_stale():
    issues = replay("notify", ISSUES, EVENT="workflow_dispatch", HIDDEN="1")
    assert len(issues) == 1
    assert issues[0]["state"] == "closed"
    assert issues[0]["refreshes"] == 1


def test_delivery_drill_never_posts_again_if_visibility_is_not_confirmed():
    result = replay("notify", ISSUES, EVENT="workflow_dispatch", HIDDEN="100", EXPECT_DELAY_ERROR="true")
    assert "not visible" in result["error"]
    assert len(result["db"]) == 1 and result["db"][0]["state"] == "closed"


def test_successive_real_incidents_retry_before_creating_another_ticket():
    issues = replay("notify", ISSUES, EVENT="workflow_run", SOURCE="Diagnose Production", HIDDEN="1")
    assert len(issues) == 1 and issues[0]["state"] == "open"
    assert issues[0]["refreshes"] == 1


def test_browser_journey_failures_block_the_summary():
    assert "journeys" in CI["jobs"]["summary"]["needs"]
    step = CI["jobs"]["summary"]["steps"][0]
    for result in ("skipped", "failure", "cancelled"):
        run = subprocess.run(["bash", "-ec", step["run"]], capture_output=True, env={
            "EVENT_NAME": "pull_request", "FRONTEND_RESULT": "success", "JOURNEY_RESULT": result,
            "APPEARANCE_RESULT": "skipped", "HEALTH_RESULT": "skipped",
            "BACKEND_RESULT": "success", "DATABASE_RESULT": "success",
        })
        assert run.returncode != 0


def test_release_is_separate_from_data_maintenance():
    repairs = list(ROOT.glob("repair-*.yml")) + [ROOT / "complete-saved-coverage.yml"]
    for path in repairs:
        workflow = yaml.safe_load(path.read_text())
        assert set(workflow[True]) == {"workflow_dispatch"}
        confirm = workflow[True]["workflow_dispatch"]["inputs"]["confirm_authorized"]
        assert confirm["type"] == "boolean" and confirm["default"] is False
        for job in workflow["jobs"].values():
            assert job["if"] == "github.ref == 'refs/heads/main' && inputs.confirm_authorized == true"
    backup = yaml.safe_load((ROOT / "backup-and-recovery.yml").read_text())
    assert set(backup[True]) == {"workflow_dispatch"}
    assert "inputs.confirm_authorized" in backup["jobs"]["backup"]["if"]
    prune = yaml.safe_load((ROOT / "prune-temporary-backups.yml").read_text())
    assert set(prune[True]) == {"schedule", "workflow_dispatch"}
    assert list(prune["jobs"]) == ["prune"]
    assert "secrets." not in str(prune)
    assert "backup_application" not in str(prune)
    assert "inputs.recover_images == true" in backup["jobs"]["recover"]["if"]


def test_release_and_rollback_share_one_checked_image_and_drain():
    import re
    revision = (ROOT.parent / "rollback-revision").read_text().strip()
    assert re.fullmatch("[a-f0-9]{40}", revision)
    deploy = yaml.safe_load((ROOT / "deploy-oracle.yml").read_text())
    rollback = yaml.safe_load((ROOT / "rollback.yml").read_text())
    assert rollback["concurrency"] == deploy["concurrency"]
    assert "default" not in rollback[True]["workflow_dispatch"]["inputs"]["revision"]
    for workflow in (deploy, rollback):
        steps = next(iter(workflow["jobs"].values()))["steps"]
        commands = "\n".join(step.get("run", "") for step in steps)
        assert commands.index("cat .github/rollback-revision") < commands.index("imagetools inspect")
        assert commands.index("imagetools inspect") < commands.index("drain_processing.py begin")
        assert commands.index("drain_processing.py begin") < commands.index("imagetools create")
        assert commands.index("verify_deployment.py") < commands.index("drain_processing.py end")
        assert "always()" in steps[-1]["if"]
    restore = next(step for step in deploy["jobs"]["build-and-deploy"]["steps"]
                   if "steps.verify.outcome" in step.get("if", ""))
    assert restore["env"]["EXPECTED_REVISION"] == "${{ steps.fallback.outputs.revision }}"


@pytest.mark.parametrize("change,short", [
    ("docs/reading-generation.md", True), ("README_CN.md", True),
    ("scripts/check_secure_exports.py", False), ("web/src/Reader.tsx", False),
    (".github/workflows/continuous-testing.yml", False), ("unknown", False),
])
def test_real_journey_selector_only_shortens_documentation(tmp_path, change, short):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "test@example.invalid")
    git("commit", "-qm", "base", "--allow-empty")
    base = git("rev-parse", "HEAD")
    path = tmp_path / change
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("fixture")
    git("add", change)
    git("commit", "-qm", "candidate")
    git("remote", "add", "origin", str(tmp_path))
    (tmp_path / "web" / "dist").mkdir(parents=True)
    output = tmp_path / "out"
    script = next(step["run"] for step in CI["jobs"]["frontend"]["steps"] if step.get("id") == "plan")
    subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=tmp_path, check=True,
                   env={"PATH": os.environ["PATH"], "BASE_REVISION": base,
                        "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(tmp_path)})
    assert json.loads(output.read_text().strip().removeprefix("lanes=")) == (
        ["reading"] if short else ["startup", "reading", "library", "controls", "tasks"])
