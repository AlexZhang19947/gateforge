"""End-to-end M2 fixtures. No live client, account or external service."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from gateforge.cli import main
from gateforge.contracts.local import digest
from gateforge.core.store import ControlPlaneStore
from gateforge.storage.local import ledger


def criterion(key, source, by=None, **extra):
    return dict(id=key, source=source, standard="Verify "+key, **({"by":by} if by else {}), **extra)


def fingerprint(root):
    return {str(p.relative_to(root)):p.read_bytes() for p in root.rglob("*") if p.is_file()}


class LocalFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.state = self.dir / "private"
        self.material = self.dir / "data"
        self.report = self.dir / "report.txt"
        self.report.write_text("Source v1, complete coverage. No exclusions.\n")
        self.repo = None
        self.task = dict(task="sample", revision=1, project="demo", goal="Document the behavior",
                         author="writer", kind="report", endpoint="report",
                         criteria=[criterion("A","artifact"),criterion("B","manual","owner")])

    def cli(self, *args, bad=False):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = main(["--state-root", str(self.state), *map(str,args)])
        self.assertEqual(code, 1 if bad else 0, output.getvalue())
        return json.loads(output.getvalue())

    def data(self, value):
        self.material.write_text(json.dumps(value))
        return self.material

    def ws(self):
        return ["--workspace",self.repo] if self.repo else []

    def register(self, previous=None, bad=False):
        args = ["--contract", self.data(self.task), *self.ws()]
        self.contract = self.cli("plan",*args)["contract"]
        return self.cli("register",*args,"--approve",self.contract,
                        *(["--previous",previous] if previous else []),bad=bad)

    def entry(self, key="initial", kind="artifact", actor="writer", number=1, **extra):
        return dict(id=key,type=kind,actor=actor,instance=extra.pop("instance","pc"),
                    session=extra.pop("session",actor),turn=extra.pop("turn",key),
                    round=number,contract=self.contract,**extra)

    def send(self, entry, file=None, *, bad=False, ref=False):
        if not file and (entry["type"] != "artifact" or self.task["kind"] == "report"):
            file = self.report if entry["type"] == "artifact" else self.dir/entry["proof"]
        args = ["receive","sample","--input",self.data(entry),*self.ws()]
        if file:
            args.extend(["--artifact",file])
        if bad:
            try:
                result = self.cli(*args)
            except AssertionError:
                self.cli(*args,bad=True)
                return
        else:
            result = self.cli(*args)
        if ref:
            return result
        return self.cli(*args,"--attest",result["reference"],bad=bad)

    def proof(self, key, kind, actor, active, criterion, **extra):
        evidence = extra.pop("evidence", "Independent confirmation of " + key)
        entry = self.entry(key,kind,actor,active["round"],candidate=active["candidate"],criterion=criterion,**extra)
        content = json.dumps(dict(receipt=entry,evidence=evidence)).encode()
        entry["proof"] = hashlib.sha256(content).hexdigest()
        (self.dir/entry["proof"]).write_bytes(content)
        return entry

    def assess(self):
        return self.cli("assess","sample")


class Reports(LocalFixture):
    def test_e1_no_tools_one_decision_after_manual_acceptance(self):
        with patch("subprocess.Popen",side_effect=AssertionError), patch("socket.socket",side_effect=AssertionError):
            planned = self.cli("plan","--contract",self.data(self.task))
            self.assertFalse(self.state.exists())
            self.assertEqual(planned["next"],"register")
            self.cli("register","--contract",self.material,"--approve","bad",bad=True)
            self.assertFalse(self.state.exists())
            self.register()
            delivery = dict(self.entry(),instance=None,session=None,turn=None)
            self.assertEqual(self.send(delivery,ref=True)["passed"],0)
            partial = self.send(delivery)
            self.assertEqual((partial["passed"],partial["missing"],partial["actor"]),(1,["B"],"owner"))
            self.assertEqual(partial,self.send(delivery))
            other = self.dir / "other"
            other.write_text("Changed materials")
            self.send(delivery,other,bad=True)
            self.assertEqual(self.assess(),partial)
            evidence = self.proof("confirm","manual","owner",partial,"B",result="pass")
            self.send(dict(evidence,verified=True),bad=True)
            self.send(dict(evidence,actor="writer",id="bad"),bad=True)
            complete = self.send(evidence)
            self.assertEqual(complete["state"],"complete")
            self.assertFalse(complete["external_authority"])
            self.assertEqual(complete,self.send(evidence))
            self.assertEqual(self.send(delivery)["original_receipt"],partial)
            before = fingerprint(self.state)
            self.assertEqual(complete,self.cli("status","--task","sample"))
            self.assertEqual(before,fingerprint(self.state))
            with ledger(self.state) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM decisions").fetchone()[0],1)
            with self.assertRaises((ValueError,RuntimeError)):
                ControlPlaneStore(self.state/"state.db")

    def test_latest_independent_check_can_supersede_completion(self):
        self.task["criteria"][1] = criterion("B","check","tests")
        self.register()
        active = self.send(self.entry())
        receipt = self.proof("check","check","tests",active,"B",result="pass",check_id="ci",
                             attempt=1,base="none",head=active["facts"]["material"])
        self.assertEqual(self.send(receipt)["state"],"complete")
        failed = dict(receipt,id="later",turn="later",result="fail",attempt=2)
        self.send(failed,bad=True)
        failed = self.proof("later","check","tests",active,"B",result="fail",check_id="ci",
                            attempt=2,base="none",head=active["facts"]["material"])
        self.assertEqual(self.send(failed)["state"],"blocked")
        self.assertEqual(self.assess()["state"],"blocked")

    def test_revision_revocation_and_origin_replay(self):
        self.register()
        first = self.entry()
        self.send(first)
        previous = self.contract
        self.task["revision"] = 2
        self.task["criteria"].pop()
        self.register(previous,bad=True)
        self.task["criteria"].extend([criterion("B","manual","owner"),criterion("C","check","tests")])
        new = self.register(previous)
        self.assertEqual((new["passed"],new["invalidated_revisions"]),(0,[1]))
        self.send(first,bad=True)
        self.send(self.entry(),bad=True)
        self.cli("revoke","sample","--approve",previous,bad=True)
        self.assertEqual(self.cli("revoke","sample","--approve",self.contract)["state"],"revoked")
        self.send(self.entry("another"),bad=True)
        self.register(previous,bad=True)

    def test_reject_untrusted_and_ambiguous_data(self):
        for change in (dict(approved=True),dict(endpoint="merge"),dict(bugfix=True),dict(revision=True),
                       dict(criteria=[criterion("A","review","writer")]),dict(task="../bad")):
            self.cli("plan","--contract",self.data(dict(self.task,**change)),bad=True)
        self.material.write_text('{"task":"a","task":"b"}')
        self.cli("plan","--contract",self.material,bad=True)
        self.register()
        ref = self.send(self.entry(),ref=True)
        self.report.write_text("Changed")
        self.cli("receive","sample","--input",self.material,"--artifact",self.report,
                 "--attest",ref["reference"],bad=True)
        self.assertEqual(self.assess()["passed"],0)

    def test_failed_registration_does_not_claim_directory(self):
        with patch("gateforge.local.register",side_effect=RuntimeError("interrupted")):
            self.register(bad=True)
        self.assertFalse(list(self.state.iterdir()))
        self.register()

    def test_old_db_never_migrated(self):
        for version in (0,1,2,3,77):
            self.state = self.dir / str(version)
            self.state.mkdir(mode=0o700)
            path = self.state/"state.db"
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute(f"PRAGMA user_version={version}")
            path.chmod(0o600)
            before = fingerprint(self.state)
            self.register(bad=True)
            self.cli("status","--task","sample",bad=True)
            self.assertEqual(before,fingerprint(self.state))


class GitHandoffs(LocalFixture):
    def git(self,*args):
        return subprocess.check_output(["git","-C",str(self.repo),*args]).decode().strip()

    def commit(self, name, value):
        (self.repo / name).write_text(value+"\n")
        self.git("add","--all")
        self.git("commit","-qm","test")
        return self.git("rev-parse","HEAD")

    def setUp(self):
        super().setUp()
        clean = {key:os.environ[key] for key in ("PATH","SystemRoot") if key in os.environ}
        clean.update(HOME=str(self.dir),XDG_CONFIG_HOME=str(self.dir))
        isolation = patch.dict(os.environ,clean,clear=True)
        isolation.start()
        self.addCleanup(isolation.stop)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.git("init","--template=","-q","-b","work")
        self.git("config","user.email","test@example.invalid")
        self.git("config","user.name","Tester")
        (self.repo/"src").mkdir()
        self.base = self.commit("src/a","old")
        self.scope = dict(repo="local",branch="work",base=self.base,allow=["src/"],deny=["src/private"],
                          required=["src/a"],expected=["src/a"])
        self.task.update(scope=self.scope,kind="commit",endpoint="commit",criteria=[criterion("A","scope")])

    def test_e2_multi_commit_history_no_writes(self):
        self.register()
        first = self.commit("src/a","new")
        second = self.commit("src/b","new")
        before = fingerprint(self.repo)
        active = self.send(self.entry())
        self.assertEqual(active["facts"]["chain"],[first,second])
        self.assertEqual(active["facts"]["paths"],["src/a","src/b"])
        self.assertEqual(active["state"],"complete")
        self.assertEqual(before,fingerprint(self.repo))

    def test_e2_patch_only_and_wrong_baseline(self):
        self.task.update(kind="patch",endpoint="patch")
        self.register()
        (self.repo/"src/a").write_text("new\n")
        diff = self.dir/"change.patch"
        diff.write_text(self.git("diff")+"\n")
        self.git("restore","src/a")
        before = fingerprint(self.repo)
        active = self.send(self.entry(),diff)
        self.assertEqual(active["endpoint"],"patch")
        self.assertNotIn("head",active["facts"])
        self.assertEqual(before,fingerprint(self.repo))
        self.commit("src/a","new")
        self.send(self.entry("wrong"),diff,bad=True)

    def test_patch_requires_real_changes(self):
        self.task.update(kind="patch",endpoint="patch")
        self.register()
        diff = self.dir/"noop.patch"
        diff.write_text("diff --git a/src/a b/src/a\n--- a/src/a\n+++ b/src/a\n@@ -1 +1 @@\n-old\n+old\n")
        self.send(self.entry(),diff,bad=True)
        diff.write_text(diff.read_text()+"+trailer\n")
        self.send(self.entry("trailer"),diff,bad=True)

    def test_symlink_patch_is_not_regular_text(self):
        path = self.repo/"src/a"
        path.unlink()
        path.symlink_to("old")
        self.git("add","src/a")
        self.git("commit","-qm","link")
        self.scope["base"] = self.git("rev-parse","HEAD")
        self.task.update(kind="patch",endpoint="patch")
        self.register()
        diff = self.dir/"link.patch"
        diff.write_text("diff --git a/src/a b/src/a\n--- a/src/a\n+++ b/src/a\n@@ -1 +1 @@\n"
                        "-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n")
        self.send(self.entry(),diff,bad=True)

    def test_patch_preserves_newline_semantics(self):
        self.task.update(kind="patch",endpoint="patch")
        self.register()
        (self.repo/"src/a").write_text("old")
        diff = self.dir/"newline.patch"
        diff.write_text(self.git("diff")+"\n")
        self.git("restore","src/a")
        self.assertEqual(self.send(self.entry(),diff)["state"],"complete")

    def test_ignored_residue(self):
        self.register()
        self.commit("src/a","new")
        (self.repo/".git/info").mkdir(exist_ok=True)
        (self.repo/".git/info/exclude").write_text("src/private\n")
        (self.repo/"src/private").write_text("extra")
        self.send(self.entry(),bad=True)

    def test_forbidden_intermediate_change_reverted(self):
        self.register()
        self.commit("src/private","secret")
        self.git("rm","src/private")
        self.commit("src/a","new")
        self.send(self.entry(),bad=True)
        self.assertEqual(self.assess()["passed"],0)

    def test_wrong_branch_alias_residue_unsafe_helper(self):
        self.register()
        self.commit("src/a","new")
        self.git("branch","-m","other")
        self.send(self.entry(),bad=True)
        self.git("branch","-m","work")
        (self.repo/"untracked").touch()
        self.send(self.entry(),bad=True)
        (self.repo/"untracked").unlink()
        alias = self.dir/"alias"
        alias.symlink_to(self.repo)
        original = self.repo
        self.repo = alias
        self.send(self.entry(),bad=True)
        self.repo = original
        self.git("config","core.fsmonitor","false")
        self.send(self.entry(),bad=True)
        self.assertEqual(self.assess()["passed"],0)

    def test_rename_into_denied_and_missing_required(self):
        self.register()
        self.commit("src/b","other")
        self.send(self.entry(),bad=True)
        self.git("mv","src/a","src/private")
        self.git("commit","-qm","move")
        self.send(self.entry(),bad=True)
        self.assertEqual(self.assess()["passed"],0)

    def review(self, key, active, issues, resolved, **extra):
        values = dict(result="fail" if issues else "pass",issues=issues,resolved=resolved,
                      read_only=True,isolated=True,covered=active["facts"]["paths"],
                      material=active["facts"]["material"])
        details = extra.pop("details", {})
        values.update(extra)
        return self.proof(key,"review","reviewer",active,"C",**values,
                          evidence=dict(observations="Inspected full diff "+key,resolutions=details))

    def test_revoked_revision_carries_unresolved_obligations(self):
        self.task.update(endpoint="review")
        self.task["criteria"].append(criterion("C","review","reviewer"))
        self.register()
        self.commit("src/a","X")
        active = self.send(self.entry())
        first = self.review("block",active,{"Q1":"Gap"},{})
        self.send(first)
        original = self.contract
        revoked = self.cli("revoke","sample","--approve",original)
        self.task["revision"] = 2
        self.register(original,bad=True)
        new = self.cli("register","--contract",self.material,*self.ws(),"--previous",original,
                       "--approve",self.contract,"--carry-review",revoked["carry_review"])
        self.assertEqual(new["open_review"]["issues"],first["issues"])
        self.send(self.entry("duplicate"),bad=True)
        self.commit("src/a","Y")
        y = self.send(self.entry("updated"))
        self.send(self.review("empty",y,{},{}),bad=True)
        detail = dict(review=digest(first),candidate=y["candidate"],observation="Fixed path")
        proof = self.review("proof",y,{},{"Q1":digest(detail)},details={"Q1":detail})
        self.assertEqual(self.send(proof)["state"],"complete")

    def test_e3_rework_stale_inputs_and_manual_close(self):
        self.task.update(endpoint="review",bugfix=True)
        self.task["criteria"].extend([criterion("B","repro","tester"),criterion("C","review","reviewer"),
                                      criterion("D","manual","owner")])
        self.register()
        self.commit("src/a","first")
        x = self.send(self.entry())
        suggestion = self.review("advice",x,{},{})
        self.assertEqual(self.send(suggestion,ref=True)["passed"],1)
        for i,change in enumerate((dict(session="writer"),dict(read_only=False),dict(isolated=False),
                                   dict(covered=[]),dict(material=digest("other")))):
            self.send(self.review("invalid"+str(i),x,{},{},**change),bad=True)
        blocking = self.review("first",x,{"Q1":"Missing regression check"},{})
        blocked = self.send(blocking)
        self.assertEqual(blocked["state"],"changes_requested")
        self.cli("rework","sample","--approve",digest("other"),bad=True)
        previous = self.contract
        self.task["revision"] = 2
        self.register(previous,bad=True)
        self.contract = previous
        old = blocked["review"]
        observed = self.proof("earlier","repro","tester",x,"B",result="fail",base=self.base,
                              head=x["facts"]["head"],evidence=dict(method="check",red="base",green="failure"),method=digest("check"),red=digest("base"),
                              green=digest("failure"),base_exit=1,head_exit=1)
        blocked = self.send(observed)
        self.cli("rework","sample","--approve",old,bad=True)
        rework = ["rework","sample","--approve",blocked["review"]]
        export = self.cli(*rework)
        self.assertEqual(export["issues"],blocking["issues"])
        self.assertEqual(export,self.cli(*rework))
        head = self.commit("src/a","second")
        self.send(dict(self.entry("wrong",number=2),session="other"),bad=True)
        y = self.send(self.entry("second",number=2))
        self.assertEqual(y["invalidated_rounds"],[1])
        self.cli(*rework,bad=True)
        self.send(suggestion,bad=True)
        self.send(self.review("empty",y,{},{}),bad=True)
        self.send(self.review("idonly",y,{},{"Q1":"Q1"}),bad=True)
        repro = self.proof("fixed","repro","tester",y,"B",result="pass",base=self.base,head=head,
                           evidence=dict(method="command+inputs",red="failed",green="passed"),
                           base_exit=1,head_exit=0,method=digest("command+inputs"),red=digest("failed"),green=digest("passed"))
        self.send(dict(repro,id="stale",head=x["facts"]["head"]),bad=True)
        self.send(dict(repro,id="same",green=repro["red"]),bad=True)
        self.send(dict(repro,id="bothbad",head_exit=1),bad=True)
        self.send(repro)
        self.send(self.review("no-detail",y,{},{"Q1":digest("Q1")}),bad=True)
        detail = dict(review=digest(blocking),candidate=y["candidate"],observation="Regression assertion added")
        approved = self.send(self.review("resolution",y,{},{"Q1":digest(detail)},details={"Q1":detail}))
        self.assertEqual((approved["passed"],approved["total"],approved["actor"]),(3,4,"owner"))
        manual = self.proof("manual","manual","owner",y,"D",result="pass")
        result = self.send(manual)
        self.assertEqual(result["state"],"complete")
        self.assertEqual(result["endpoint"],"review")
        self.assertFalse(result["external_authority"])

    def test_explicit_waiver_never_recorded_as_test_pass(self):
        self.task.update(bugfix=True)
        self.task["criteria"].append(criterion("B","repro","tester",waiver_by="owner"))
        self.register()
        self.commit("src/a","new")
        active = self.send(self.entry())
        waiver = self.proof("waive","waiver","owner",active,"B",reason="No historical fixture")
        self.send(dict(waiver,id="other",actor="tester"),bad=True)
        result = self.send(waiver)
        self.assertEqual((result["state"],result["passed"],result["waived"]),("complete",1,1))

    def test_review_missing_turn_or_unattested_reference_never_satisfies_m2(self):
        self.task.update(endpoint="review")
        self.task["criteria"].append(criterion("C","review","reviewer"))
        self.register()
        self.commit("src/a","candidate_v1")
        active = self.send(self.entry())
        self.assertEqual((active["state"], active["passed"]), ("awaiting_evidence", 1))

        # Partial origin (session present, turn missing) is rejected before even recording a reference.
        partial_origin = self.review("missing-turn", active, {}, {}, session="thr_syn_1", turn=None)
        self.send(partial_origin, bad=True)

        # Fully null origin can be recorded only as an unsigned reference, never attested for review.
        null_origin = self.review("null-origin", active, {}, {}, instance=None, session=None, turn=None)
        ref_only = self.send(null_origin, ref=True)
        self.assertIn("reference", ref_only)
        self.assertEqual((ref_only["state"], ref_only["passed"]), ("awaiting_evidence", 1))
        self.send(null_origin, bad=True)

        # Unattested reference with complete shape still leaves M2 review pending.
        unattested = self.review("unattested-pass", active, {}, {}, session="thr_syn_2", turn="turn_syn_2")
        ref_out = self.send(unattested, ref=True)
        self.assertEqual((ref_out["state"], ref_out["passed"], ref_out["missing"]), ("awaiting_evidence", 1, ["C"]))
        assessed = self.assess()
        self.assertEqual((assessed["state"], assessed["passed"], assessed["missing"]), ("awaiting_evidence", 1, ["C"]))
