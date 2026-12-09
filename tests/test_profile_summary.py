"""final.person_profile 동기화 및 비동기 AI 3줄 요약 워커 단위 테스트."""

import io
import json
import unittest
from unittest.mock import patch

from app.services.profile_summary import (
    SUMMARY_PROMPT_VERSION,
    _summary_profile_items,
    call_openai_summary,
    compute_source_hash,
    extract_profile_fields,
)


class ProfileSummaryUnitTest(unittest.TestCase):
    def test_extract_profile_fields_normalizes_certs_and_text(self):
        certs, activities, awards = extract_profile_fields(
            {
                "certifications": [
                    {"cert_name": "정보처리기사", "issuer": "한국산업인력공단", "acquired_date": "2018-05-01"},
                    "AWS SAA",
                    {"cert_name": "  "},
                ],
                "expert_activities": "  사내 아키텍처 위원  ",
                "awards": ["2023 Best PM", ""],
            }
        )
        self.assertEqual(
            certs,
            [
                {"cert_name": "정보처리기사", "issuer": "한국산업인력공단", "acquired_date": "2018-05-01"},
                {"cert_name": "AWS SAA", "issuer": None, "acquired_date": None},
            ],
        )
        self.assertEqual(activities, "사내 아키텍처 위원")
        self.assertEqual(awards, "2023 Best PM")

    def test_extract_profile_fields_treats_dash_as_none(self):
        certs, activities, awards = extract_profile_fields(
            {"certifications": None, "expert_activities": "-", "awards": "  "}
        )
        self.assertEqual(certs, [])
        self.assertIsNone(activities)
        self.assertIsNone(awards)

    def test_summary_selects_the_latest_named_items_without_source_details(self):
        items = _summary_profile_items(
            ["날짜 없는 자격", {"cert_name": "AWS SAA", "issuer": "AWS", "acquired_date": "2021-05-01"},
             {"name": "ITIL Foundation", "acquiredDate": "2024-08-15"}],
            "- 2023년 올해의 PL (2023-11-06 / 사내)\n  - 2026년 사업 내용\n"
            "- 2023년 기술상 (2023-05-01 / 사내)\n- 2021년 이전 포상",
        )
        self.assertEqual(items, {
            "certifications": [{"name": "ITIL Foundation", "year": 2024}],
            "awards": [{"title": "올해의 PL", "year": 2023}],
        })
        self.assertEqual(_summary_profile_items(None, "포상 원문"), {"certifications": [], "awards": []})

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.services.profile_summary.urllib.request.urlopen")
    def test_luna_request_uses_supported_chat_completion_options(self, urlopen):
        urlopen.return_value = io.BytesIO(json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": "첫 줄\n둘째 줄\n셋째 줄"}}],
        }).encode())
        summary_input = {"awards": [{"title": "올해의 PL", "year": 2023}]}
        result = call_openai_summary(summary_input, model="gpt-6-luna")

        request = urlopen.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["max_completion_tokens"], 400)
        self.assertNotIn("max_tokens", body)
        self.assertNotIn("temperature", body)
        self.assertEqual(json.loads(body["messages"][1]["content"]), summary_input)
        self.assertEqual(result, "첫 줄\n둘째 줄\n셋째 줄")

    def test_source_hash_changes_on_model_or_input_change(self):
        base = {"participations": [], "skills": [], "certifications": [], "expert_activities": None, "awards": None}
        h1 = compute_source_hash(base, model="gpt-6-luna", prompt_version=SUMMARY_PROMPT_VERSION)
        h2 = compute_source_hash(base, model="gpt-6-luna", prompt_version=SUMMARY_PROMPT_VERSION)
        h3 = compute_source_hash(base, model="gpt-6-sol", prompt_version=SUMMARY_PROMPT_VERSION)
        h4 = compute_source_hash(dict(base, awards="Best PM"), model="gpt-6-luna", prompt_version=SUMMARY_PROMPT_VERSION)

        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, h3)
        self.assertNotEqual(h1, h4)


if __name__ == "__main__":
    unittest.main()
