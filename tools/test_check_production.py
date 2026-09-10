"""Evidence-focused temporary fixtures, including a real tiny WAV/MP3 decode."""
import hashlib
import json
import math
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import check_production as gate


def digest(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ProductionGateTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg is required for the real local audio fixture")
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / "units").mkdir(); (self.root / "delivery").mkdir(); (self.root / "config").mkdir(); (self.root / "source").mkdir(); (self.root / "evidence").mkdir()
        self.make_audio()
        self.plan = {"units": [
            {"id": "u001", "source_id": "s001", "zh_text": "不可以。"},
            {"id": "u002", "source_id": "s001", "zh_text": "仍然不可以。"},
            {"id": "u003", "source_id": "s002", "zh_text": "现在可以。"}],
            "reading_units": [
                {"id": "r001", "parent_id": "u001", "text": "不可以。"},
                {"id": "r002", "parent_id": "u002", "text": "仍然不可以。"},
                {"id": "r003", "parent_id": "u003", "text": "现在可以。"}],
            "chapters": [{"id": "c001", "start_unit_id": "u001", "title": "开场"}, {"id": "c002", "start_unit_id": "u003", "title": "结尾"}]}
        self.write("plan.json", self.plan); plan_hash = digest(self.root / "plan.json")
        self.timing = [{"id": "u001", "start": 0.0, "end": 1.0}, {"id": "u002", "start": 1.0, "end": 2.0}, {"id": "u003", "start": 2.0, "end": 3.0}]
        bilingual = [{**row, "zh_text": self.plan["units"][i]["zh_text"]} for i, row in enumerate(self.timing)]
        self.write("timing.json", {"units": self.timing}); self.write("bilingual.json", {"units": bilingual})
        manifests = []
        for unit in self.plan["units"]:
            p = self.root / "units" / (unit["id"] + ".wav"); shutil.copy2(self.root / "delivery/final.wav", p)
            manifests.append({"id": unit["id"], "wav": p.relative_to(self.root).as_posix(), "status": "passed", "wav_sha256": digest(p)})
        self.write("manifest.json", {"units": manifests})
        self.write("completion.json", {"plan_file_sha256": plan_hash, "units": [{"id": row["id"], "status": "passed", "wav_sha256": row["wav_sha256"]} for row in manifests]})
        self.write("tokenizer.json", {"plan_file_sha256": plan_hash, "units": [{"id": "r001", "tokens": 5, "passed": True, "internal_segments": [{"text": "不可以。", "tokens": 5}]}, {"id": "r002", "tokens": 6, "passed": True, "internal_segments": [{"text": "仍然不可以。", "tokens": 6}]}, {"id": "r003", "tokens": 5, "passed": True, "internal_segments": [{"text": "现在可以。", "tokens": 5}]}]})
        qa_rows = []
        for row in manifests:
            evidence_name = "evidence/" + row["id"] + ".json"; self.write(evidence_name, {"unit": row["id"]})
            qa_rows.append({"id": row["id"], "status": "passed", "evidence_type": "new_asr", "unit_wav_sha256": row["wav_sha256"], "checks": dict.fromkeys(["negation", "numbers", "proper_nouns", "roles", "content"], "passed"), "evidence_path": evidence_name, "evidence_sha256": digest(self.root / evidence_name)})
        self.write("qa.json", {"units": qa_rows})
        self.write("source/s001.txt", "source one"); self.write("source/s002.txt", "source two")
        self.write("inventory.json", {"sources": [{"id": "s001", "path": "source/s001.txt", "sha256": digest(self.root / "source/s001.txt")}, {"id": "s002", "path": "source/s002.txt", "sha256": digest(self.root / "source/s002.txt")} ]})
        self.write("coverage.json", {"plan_file_sha256": plan_hash, "sources": [{"source_id": "s001", "unit_ids": ["u001", "u002"]}, {"source_id": "s002", "unit_ids": ["u003"]}]})
        self.write("evidence/issue.json", {"fixed": True})
        self.write("issues.json", {"issues": [{"id": "I1", "severity": "must-fix", "status": "closed", "reason": "corrected", "evidence_path": "evidence/issue.json", "evidence_sha256": digest(self.root / "evidence/issue.json"), "current_path": "qa.json", "current_sha256": digest(self.root / "qa.json")} ]})
        shutil.copy2(self.root / "delivery/final.wav", self.root / "ref.wav")
        self.write("references.json", {"references": [{"path": "ref.wav", "sha256": digest(self.root / "ref.wav")} ]})
        self.write("subtitles.srt", "1\n00:00:00,000 --> 00:00:01,000\n不可以。\n\n2\n00:00:01,000 --> 00:00:02,000\n仍然不可以。\n\n3\n00:00:02,000 --> 00:00:03,000\n现在可以。\n")
        self.write("chapters.json", {"chapters": [{"id": "c001", "unit_id": "u001", "start": 0.0, "title": "开场"}, {"id": "c002", "unit_id": "u003", "start": 2.0, "title": "结尾"}]})
        self.make_editorial()
        self.config = {"schema_version": 1, "project_root": str(self.root), "episode_number": "900", "plan": "plan.json", "timing": "timing.json", "bilingual": "bilingual-production.json", "delivery_dir": "delivery", "unit_manifest": {"path": "manifest.json", "journal": "completion.json"}, "content_qa": "qa.json", "issues": "issues.json", "pre_review": "pre.json", "final_review": "final.json", "tokenizer_report": "tokenizer.json", "source_coverage": "coverage.json", "source_inventory": "inventory.json", "reference_evidence": "references.json", "subtitles": "subtitles.srt", "chapters": "chapters.json", "delivery_gate": {"registry_path": "registry.json", "candidate": self.candidate}}
        pre_hashes = {"plan_file_sha256": plan_hash, "tokenizer_report_sha256": digest(self.root / "tokenizer.json"), "source_coverage_sha256": digest(self.root / "coverage.json"), "reference_evidence_sha256": digest(self.root / "references.json")}
        final_hashes = {"plan_file_sha256": plan_hash, "final_wav_sha256": digest(self.root / "delivery/final.wav"), "final_mp3_sha256": digest(self.root / "delivery/final.mp3"), "issues_sha256": digest(self.root / "issues.json"), "content_qa_sha256": digest(self.root / "qa.json"), "timing_sha256": digest(self.root / "timing.json"), "bilingual_sha256": digest(self.root / "bilingual-production.json"), "unit_manifest_sha256": digest(self.root / "manifest.json"), "subtitles_sha256": digest(self.root / "subtitles.srt"), "chapters_sha256": digest(self.root / "chapters.json"), "introduction_sha256": digest(self.root / "intro.md"), "editorial_review_sha256": digest(self.root / "editorial.json")}
        self.write("pre.json", {"model_requested": "gpt-6-astra", "reasoning_effort": "low", "decision": "ACCEPT", "scope": ["fixture"], "input_hashes": pre_hashes})
        pre_hashes["source_inventory_sha256"] = digest(self.root / "inventory.json")
        self.write("pre.json", {"model_requested": "gpt-6-astra", "reasoning_effort": "low", "decision": "ACCEPT", "scope": ["fixture"], "input_hashes": pre_hashes})
        final_hashes.update(pre_review_sha256=digest(self.root / "pre.json"), bilingual_md_sha256=digest(self.root / "delivery/bilingual.md"), show_notes_md_sha256=digest(self.root / "delivery/show_notes.md"))
        self.write("final.json", {"model_requested": "gpt-6-astra", "reasoning_effort": "low", "decision": "ACCEPT", "scope": ["fixture"], "input_hashes": final_hashes})
        self.write("gate.json", self.config)

    def make_editorial(self):
        self.write("bilingual-production.json", {"units": [{**row, "zh_text": self.plan["units"][i]["zh_text"]} for i, row in enumerate(self.timing)]})
        editorial_units = [{"id": row["id"], "start": row["start"], "zh_text": self.plan["units"][i]["zh_text"]} for i, row in enumerate(self.timing)]
        self.write("delivery/bilingual.json", editorial_units); self.write("delivery/show_notes.json", [{"id": "c001", "unit_id": "u001", "start": 0.0, "title": "开场"}, {"id": "c002", "unit_id": "u003", "start": 2.0, "title": "结尾"}])
        self.write("delivery/bilingual.md", "fixture"); shutil.copy2(self.root / "subtitles.srt", self.root / "delivery/chinese.srt"); self.write("delivery/show_notes.md", "fixture")
        self.write("config/localizer-output.local.json", {"contact_wechat": "demo"})
        intro = "# 900｜测试标题｜Test Podcast EP.1\n\n📝" + "测试内容" * 160 + " Original title Test Podcast\n\n🎙" + "主持人介绍" * 30 + "\n\n⏱\n00:00 开场\n00:02 结尾\n\n微信： demo\n"
        self.write("intro.md", intro)
        self.candidate = {"number": "900", "id": "fixture", "chinese_title": "测试标题", "podcast": "Test Podcast", "original_episode": "1", "original_title": "Original title", "introduction": "intro.md", "delivery": "delivery", "editorial_review": "editorial.json"}
        self.write("registry.json", {"episodes": [self.candidate]})
        hashes = {"intro.md": digest(self.root / "intro.md"), "delivery/bilingual.json": digest(self.root / "delivery/bilingual.json"), "delivery/show_notes.json": digest(self.root / "delivery/show_notes.json")}
        self.write("editorial.json", {"reviewer": "fixture", "notes": "fixture", "checks": dict.fromkeys(["content_faithful", "sufficient_detail", "host_roles", "chapter_meaning"], True), "hashes": hashes})

    def write(self, name, value):
        path = self.root / name; path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) if not isinstance(value, str) else value, encoding="utf-8")

    def make_audio(self):
        wav_path = self.root / "delivery/final.wav"
        with wave.open(str(wav_path), "wb") as out:
            out.setparams((1, 2, 16000, 16000 * 3, "NONE", "not compressed"))
            samples = [int(3200 * math.sin(2 * math.pi * 440 * n / 16000)) for n in range(16000 * 3)]
            out.writeframes(struct.pack("<" + "h" * len(samples), *samples))
        subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-y", "-i", str(wav_path), str(self.root / "delivery/final.mp3")], check=True)

    def errors(self):
        # v0.3 fixture retains old structural regression coverage, not v0.4 approval.
        return gate.validate_config(json.loads((self.root / "gate.json").read_text(encoding="utf-8")), legacy_audit=True)

    def test_valid_fixture_and_real_audio_measurement(self):
        self.assertEqual(self.errors(), [])
        peak, status = gate.ffmpeg_audio(self.root / "delivery/final.mp3")
        self.assertEqual(status, "ok"); self.assertLessEqual(peak, -1.0)

    def test_three_sub_ids_token_limit_coverage_and_negation(self):
        token = json.loads((self.root / "tokenizer.json").read_text(encoding='utf-8')); token["units"][2]["tokens"] = 121; self.write("tokenizer.json", token)
        coverage = json.loads((self.root / "coverage.json").read_text(encoding='utf-8')); coverage["sources"][0]["unit_ids"] = ["u001"]; self.write("coverage.json", coverage)
        qa = json.loads((self.root / "qa.json").read_text(encoding='utf-8')); del qa["units"][1]["checks"]["negation"]; self.write("qa.json", qa)
        errors = self.errors()
        self.assertIn("tokenizer_not_passed:r003", errors); self.assertIn("source_coverage_missing:s001", errors); self.assertIn("qa_content_checks_missing:u002", errors)

    def test_stale_review_subtitle_chapter_and_peak_failure(self):
        timing = json.loads((self.root / "timing.json").read_text(encoding='utf-8')); timing["units"][0]["end"] = 1.1; self.write("timing.json", timing)
        chapters = json.loads((self.root / "chapters.json").read_text(encoding='utf-8')); chapters["chapters"][1]["start"] = 1.0; self.write("chapters.json", chapters)
        self.write("subtitles.srt", "1\n00:00:00,000 --> 00:00:01,000\n错字\n\n2\n00:00:01,000 --> 00:00:02,000\n仍然不可以。\n\n3\n00:00:02,000 --> 00:00:03,000\n现在可以。\n")
        with mock.patch.object(gate, "ffmpeg_audio", return_value=(-0.5, "ok")):
            errors = self.errors()
        self.assertNotIn("pre_review_stale_inputs", errors); self.assertIn("final_review_stale_inputs", errors)
        self.assertIn("chapter_actual_start_mismatch:c002", errors); self.assertIn("subtitle_timing_or_text_mismatch:u001", errors); self.assertIn("mp3_true_peak_over_minus_1", errors)

    def test_negative_tokens_open_critical_and_required_delivery_gate(self):
        token = json.loads((self.root / "tokenizer.json").read_text(encoding='utf-8')); token["units"][0]["tokens"] = -1; self.write("tokenizer.json", token)
        issues = json.loads((self.root / "issues.json").read_text(encoding='utf-8')); issues["issues"].append({"id": "I2", "severity": "critical", "status": "open"}); self.write("issues.json", issues)
        config = json.loads((self.root / "gate.json").read_text(encoding='utf-8')); del config["delivery_gate"]; self.write("gate.json", config)
        errors = self.errors()
        self.assertIn("tokenizer_not_passed:r001", errors); self.assertIn("open_mustfix:I2", errors); self.assertIn("delivery_gate_missing", errors)

    def test_internal_split_and_duplicate_registry_cannot_pass(self):
        token = json.loads((self.root / "tokenizer.json").read_text(encoding='utf-8'))
        token["units"][0]["internal_segments"] = [{"text": "不", "tokens": 2}, {"text": "可以。", "tokens": 3}]
        self.write("tokenizer.json", token)
        self.write("registry.json", {"episodes": [self.candidate, self.candidate]})
        errors = self.errors()
        self.assertIn("tokenizer_not_passed:r001", errors)
        self.assertIn("registry_duplicate_number", errors)

    def test_many_source_segments_per_unit_and_missing_config(self):
        self.assertEqual(gate.source_ids({"source_ids": ["1", "2", "3"]}), ["1", "2", "3"])
        with self.assertRaises(gate.GateError): gate.source_ids({"source_ids": ["1", "1"]})
        self.assertTrue(gate.validate_config({"schema_version": 1, "project_root": str(self.root), "episode_number": "900"})[0].startswith("invalid_config:"))
        self.plan["units"][0].pop("source_id")
        self.plan["units"][0]["source_ids"] = ["s001", "s002"]
        self.write("plan.json", self.plan)
        coverage = json.loads((self.root / "coverage.json").read_text(encoding='utf-8'))
        coverage["sources"][1]["unit_ids"] = ["u001", "u003"]
        self.write("coverage.json", coverage)
        self.assertFalse(any(e.startswith("source_coverage_missing:") for e in self.errors()))

    def test_checked_subtitle_differs_from_delivery_and_stale_markdown(self):
        self.write("delivery/chinese.srt", "wrong actual delivery")
        self.write("delivery/bilingual.md", "changed after review")
        errors = self.errors()
        self.assertIn("delivery_subtitle_mismatch", errors)
        self.assertIn("final_review_stale_inputs", errors)

    def test_inventory_omission_nonempty_exception_and_unknown_severity(self):
        self.write("source/s003.txt", "unplanned source")
        inventory = json.loads((self.root / "inventory.json").read_text(encoding='utf-8')); inventory["sources"].append({"id": "s003", "path": "source/s003.txt", "sha256": digest(self.root / "source/s003.txt")}); self.write("inventory.json", inventory)
        coverage = json.loads((self.root / "coverage.json").read_text(encoding='utf-8')); coverage["sources"].append({"source_id": "s003", "unit_ids": []}); coverage["sources"][0]["unit_ids"] = []; self.write("coverage.json", coverage)
        issues = json.loads((self.root / "issues.json").read_text(encoding='utf-8')); issues["issues"].append({"id": "I3", "severity": "urgent-ish", "status": "open"}); self.write("issues.json", issues)
        errors = self.errors()
        self.assertIn("source_coverage_missing:s003", errors); self.assertIn("source_coverage_missing:s001", errors); self.assertIn("issue_severity_invalid:I3", errors)


if __name__ == "__main__":
    unittest.main(verbosity=2)
