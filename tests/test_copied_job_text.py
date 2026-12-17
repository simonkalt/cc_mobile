"""Copied Indeed text has no job-posting DOM, so selectors used to miss it."""

import asyncio
import html
import unittest
from unittest.mock import patch

from job_url_analyzer import (
    extract_from_html,
    html_for_pasted_job_text,
    parse_copied_job_text,
    parse_pasted_job_text,
)

INDEED_URL = (
    "https://www.indeed.com/viewjob?jk=635ec68e13a48a82&from=shareddesktop_copy"
)

# Header is the Indeed copy that was failing. The body is the same posting,
# shortened, and still long enough to be a real description.
PASTE = """Director of Innovation and Technology
The Siemon Company
\u00b7
4.1
Remote
Remote

Apply on company site


Job details
Pay information not provided
Remote
Full job description
Posted: December 15, 2026
Location: Remote
POSITION PURPOSE:

This position provides leadership for Siemon's global innovation and technology activities. The Director of Innovation and Technology is responsible for developing and maintaining an integrated innovation roadmap that connects corporate strategy, customer and market needs, product roadmaps, industry standards, emerging technologies, intellectual property, and engineering execution.

This individual will identify and assess technologies that can create differentiated value for Siemon in data center, enterprise, industrial, and adjacent markets.

QUALIFICATIONS:

BS degree in Engineering, Applied Science, Computer Science, or a related technical discipline required. Advanced technical degree preferred. Ten or more years of experience in engineering, R&D, product management, technology strategy, or innovation leadership.

ESSENTIAL FUNCTIONS:

Own Siemon's innovation and technology-intelligence roadmap process as an individual contributor while establishing consistent methods for assessment, analysis, prioritization, and transfer into product development.

ESTIMATED TRAVEL: 15-30% depending on business needs
"""


class CopiedJobTextTests(unittest.TestCase):
    def test_plain_pre_wrapper_fills_title_company_and_description(self):
        page = (
            "<!DOCTYPE html><html><body><pre>"
            + html.escape(PASTE)
            + "</pre></body></html>"
        )
        result = extract_from_html(page, INDEED_URL)

        self.assertEqual(result.company, "The Siemon Company")
        self.assertEqual(result.job_title, "Director of Innovation and Technology")
        self.assertTrue(result.job_description.startswith("POSITION PURPOSE:"))
        self.assertIn("differentiated value for Siemon", result.job_description)
        self.assertIn("ESTIMATED TRAVEL: 15-30%", result.job_description)
        self.assertIn("R&D", result.job_description)
        self.assertNotIn("Apply on company site", result.job_description)
        self.assertNotIn("Pay information not provided", result.job_description)
        self.assertNotIn("Full job description", result.job_description)
        self.assertTrue(result.is_complete)
        self.assertIn("copied-text", result.method or "")
        self.assertFalse(result.hiring_manager)

    def test_structured_markup_is_read_by_the_indeed_selectors(self):
        parsed = parse_copied_job_text(PASTE)
        self.assertIsNotNone(parsed)
        page = (
            "<!DOCTYPE html><html><body>"
            '<h1 data-testid="job-title">'
            + html.escape(parsed["job_title"])
            + "</h1>"
            '<div class="company" data-testid="inlineHeader-companyName">'
            + html.escape(parsed["company"])
            + "</div>"
            '<div id="jobDescriptionText"><pre>'
            + html.escape(parsed["job_description"])
            + "</pre></div>"
            "</body></html>"
        )
        result = extract_from_html(page, INDEED_URL)

        self.assertEqual(result.company, "The Siemon Company")
        self.assertEqual(result.job_title, "Director of Innovation and Technology")
        self.assertTrue(result.job_description.startswith("POSITION PURPOSE:"))
        self.assertIn("ESTIMATED TRAVEL: 15-30%", result.job_description)
        self.assertEqual(result.method, "beautifulsoup-indeed")
        self.assertTrue(result.is_complete)

    def test_company_rating_on_the_same_line(self):
        text = (
            "Director of Innovation and Technology\n"
            "The Siemon Company \u00b7 4.1\n"
            "Remote\n"
            "Full job description\n"
            "Posted: December 15, 2026\n"
            "POSITION PURPOSE:\n\n"
            + ("This position provides leadership for global innovation. " * 6)
        )
        parsed = parse_copied_job_text(text)
        self.assertEqual(parsed["company"], "The Siemon Company")
        self.assertEqual(parsed["job_title"], "Director of Innovation and Technology")
        self.assertTrue(parsed["job_description"].startswith("POSITION PURPOSE:"))

    def test_script_on_a_fetched_page_is_not_treated_as_a_paste(self):
        page = (
            "<!DOCTYPE html><html><head><script>var x = 1;</script></head>"
            "<body><pre>" + html.escape(PASTE) + "</pre></body></html>"
        )
        result = extract_from_html(page, INDEED_URL)
        self.assertFalse(result.has_minimum_data())

    def test_repeated_title_uses_the_opening_sentence_as_the_company(self):
        text = """Job Description - Dir, Software Engineering - Remote (2387724)

Dir, Software Engineering - Remote
-2387724
Optum Tech is a global leader in health care innovation. Our teams develop cutting-edge solutions that help people live healthier lives and help make the health system work better for everyone.

As the Director, Adobe Experience Platform Engineering, you will lead the engineering teams that build UnitedHealthcare's enterprise Adobe Experience Cloud ecosystem.

At UnitedHealth Group, our mission is to help people live healthier lives and help make the health system work better for everyone.
"""
        parsed = parse_copied_job_text(text)
        self.assertEqual(parsed["company"], "Optum Tech")
        self.assertEqual(parsed["job_title"], "Dir, Software Engineering - Remote")
        self.assertTrue(
            parsed["job_description"].startswith(
                "Optum Tech is a global leader in health care innovation."
            )
        )
        self.assertNotIn("-2387724", parsed["job_description"])
        self.assertIn("UnitedHealth Group", parsed["job_description"])

        page = (
            "<!DOCTYPE html><html><body><pre>"
            + html.escape(text)
            + "</pre></body></html>"
        )
        result = extract_from_html(page, "https://careers.example.com/job/2387724")
        self.assertEqual(result.company, "Optum Tech")
        self.assertEqual(result.job_title, "Dir, Software Engineering - Remote")

    def test_structured_paste_replaces_a_repeated_title_company(self):
        description = (
            "-2387724\n\n"
            "Optum Tech is a global leader in health care innovation. "
            "Our teams develop cutting-edge solutions that help people live healthier lives.\n\n"
            "At UnitedHealth Group, our mission is to help people live healthier lives."
        )
        page = (
            "<!DOCTYPE html><html><body>"
            '<h1 data-testid="job-title">Job Description - Dir, Software Engineering - Remote (2387724)</h1>'
            '<div class="company" data-testid="inlineHeader-companyName">'
            "Dir, Software Engineering - Remote</div>"
            '<div id="jobDescriptionText"><pre>'
            + html.escape(description)
            + "</pre></div></body></html>"
        )
        result = extract_from_html(page, "https://careers.example.com/job/2387724")
        self.assertEqual(result.company, "Optum Tech")
        self.assertEqual(result.job_title, "Dir, Software Engineering - Remote")
        self.assertTrue(result.job_description.startswith("Optum Tech is a global leader"))
        self.assertNotIn("UnitedHealth Group", result.company)

    def test_parse_text_endpoint_reads_the_opening_company(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.routers.job_url import router

        text = """Job Description - Dir, Software Engineering - Remote (2387724)

Dir, Software Engineering - Remote
-2387724
Optum Tech is a global leader in health care innovation. Our teams develop cutting-edge solutions that help people live healthier lives and help make the health system work better for everyone.

As the Director, Adobe Experience Platform Engineering, you will lead the engineering teams.
"""
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)

        short = client.post("/api/job-url/parse-text", json={"text": "Too short"})
        self.assertEqual(short.status_code, 400)

        response = client.post("/api/job-url/parse-text", json={"text": text})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["company"], "Optum Tech")
        self.assertEqual(body["job_title"], "Dir, Software Engineering - Remote")
        self.assertTrue(
            body["full_description"].startswith("Optum Tech is a global leader")
        )

    def test_description_that_starts_with_the_section_label_names_fico(self):
        text = """Full job description
FICO (NYSE: FICO) is a leading global analytics software company, helping businesses in 100+ countries make better decisions. Join our world-class team today and fulfill your career potential!

The Opportunity

As Senior Director, Product Management you will own the strategy, roadmap, and delivery of our next-best action solution set. NBA helps clients decide, in real time, the most valuable action to take with each customer.
"""
        parsed = parse_copied_job_text(text)
        self.assertEqual(parsed["company"], "FICO")
        self.assertEqual(parsed["job_title"], "Senior Director, Product Management")
        self.assertTrue(
            parsed["job_description"].startswith(
                "FICO (NYSE: FICO) is a leading global analytics software company"
            )
        )
        self.assertNotIn("Full job description", parsed["job_description"])

        result = extract_from_html(
            html_for_pasted_job_text(text),
            "https://pasted-job.local/posting",
        )
        self.assertEqual(result.company, "FICO")
        self.assertEqual(result.job_title, "Senior Director, Product Management")
        self.assertTrue(result.is_complete)

    def test_pasted_text_wrapper_fills_company_from_the_opening_sentence(self):
        text = """Job Description - Dir, Software Engineering - Remote (2387724)

Dir, Software Engineering - Remote
-2387724
Optum Tech is a global leader in health care innovation. Our teams develop cutting-edge solutions that help people live healthier lives and help make the health system work better for everyone.

As the Director, Adobe Experience Platform Engineering, you will lead the engineering teams.
"""
        result = extract_from_html(
            html_for_pasted_job_text(text),
            "https://pasted-job.local/posting",
        )
        self.assertEqual(result.company, "Optum Tech")
        self.assertEqual(result.job_title, "Dir, Software Engineering - Remote")
        self.assertTrue(result.is_complete)

    def test_rules_that_find_company_and_title_do_not_call_the_model(self):
        text = """Full job description
FICO (NYSE: FICO) is a leading global analytics software company, helping businesses in 100+ countries make better decisions. Join our world-class team today and fulfill your career potential!

The Opportunity

As Senior Director, Product Management you will own the strategy, roadmap, and delivery of our next-best action solution set. NBA helps clients decide, in real time, the most valuable action to take with each customer.
"""
        with patch("job_url_analyzer.extract_pasted_fields_with_llm") as ask:
            result = asyncio.run(parse_pasted_job_text(text))
        ask.assert_not_called()
        self.assertTrue(result["success"])
        self.assertEqual(result["company"], "FICO")
        self.assertEqual(result["job_title"], "Senior Director, Product Management")

    def test_missing_company_asks_the_model_and_keeps_the_paste(self):
        text = (
            "Please review the attached responsibilities and the team structure. "
            "The work covers planning, delivery, and stakeholder updates across regions. "
        ) * 3

        def fake(_text, anthropic_client=None):
            return {
                "company": "Northwind",
                "job_title": "Platform Engineer",
                "hiring_manager": "",
            }

        with patch("job_url_analyzer.extract_pasted_fields_with_llm", fake):
            result = asyncio.run(parse_pasted_job_text(text))
        self.assertTrue(result["success"])
        self.assertEqual(result["company"], "Northwind")
        self.assertEqual(result["job_title"], "Platform Engineer")
        self.assertIn(
            "Please review the attached responsibilities",
            result["full_description"],
        )
        self.assertNotIn("Northwind", result["full_description"])

    def test_model_failure_returns_an_unsuccessful_parse(self):
        text = (
            "Please review the attached responsibilities and the team structure. "
        ) * 6
        with patch(
            "job_url_analyzer.extract_pasted_fields_with_llm",
            side_effect=RuntimeError("model down"),
        ):
            result = asyncio.run(parse_pasted_job_text(text))
        self.assertFalse(result["success"])
        self.assertEqual(result["company"], "Not specified")
        self.assertEqual(result["job_title"], "Not specified")

    def test_a_paragraph_is_not_a_job_posting(self):
        self.assertIsNone(
            parse_copied_job_text("We build connectivity products for data centers. " * 12)
        )


if __name__ == "__main__":
    unittest.main()
