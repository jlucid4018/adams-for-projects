"""Offline regressions from coriumrecords-site 0a54008e, 2026-12-23 posting day."""
import io
import itertools
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from adams_for_projects import cli
from adams_for_projects.review import classify_title


CALLAWAY = ("LER 2026-001-00 for Callaway Plant, Unit No. 1, "
            "Loss of Switchyard Bus Causes Safety System Actuations")
DOCKET = "05000483"


def doc(acc, title, docket=DOCKET, ext="pdf"):
    return dict(DocumentTitle=title, AccessionNumber=acc, DocketNumber=docket,
                Url=f"https://www.nrc.gov/docs/{acc[:6]}/{acc}.{ext}")


# Only the five retained rows are available. These are not the entire APS intake.
PICKS = [
    doc("ML26349A960", CALLAWAY, [], "html"),
    doc("ML26349A963", CALLAWAY, [DOCKET]),
    doc("ML26349C471", "LER 2026-003-00 for Waterford Steam Electric Station, Unit 3, "
        "Automatic Reactor Trip During Turbine Testing and Actuation of Safety Systems", ["05000382"]),
    doc("ML26349B325", "LER 2026-003-01 for Browns Ferry Nuclear Plant, Unit 2, Core Spray "
        "System Loops I and II Inoperable due to Failed Room Cooler Fan Motors", ["05000260"]),
    doc("ML26349A961", "Submittal of " + CALLAWAY, [DOCKET]),
]
MEMBERS = [PICKS[i] for i in (0, 4, 1)]
LINKS = [PICKS[i]["Url"] for i in (1, 0, 4)]


class EventFamilyTests(unittest.TestCase):
    def test_retained_five_in_every_order(self):
        topics = cli._top_topics_no_repeats(PICKS, 5)
        self.assertEqual([t["best_doc"] for t in topics], [PICKS[i] for i in (1, 2, 3)])
        family = topics[0]
        self.assertEqual(family["accessions"], [m["AccessionNumber"] for m in MEMBERS])
        self.assertEqual(family["urls"], LINKS)
        self.assertEqual(family["dockets"], [DOCKET])
        self.assertEqual(family["review"], classify_title(CALLAWAY))
        self.assertEqual(family["review"]["rank_score"], 96)
        for order in itertools.permutations(PICKS):
            self.assertEqual(cli._top_topics_no_repeats(list(order), 5), topics)

    def test_pdf_preference_requires_qualified_original_and_tied_title(self):
        for variant in [PICKS[4], dict(PICKS[1], Url=PICKS[4]["Url"]),
                        dict(PICKS[1], Url="https://www.nrc.gov.example/ML26349A963.pdf")]:
            with self.subTest(variant=variant):
                group, = cli._top_topics_no_repeats([variant, PICKS[0]], 5)
                self.assertEqual(group["best_doc"], PICKS[0])
        generic = [dict(PICKS[i], DocumentTitle="Annual Report", DocketNumber=DOCKET)
                   for i in (0, 1)]
        group, = cli._top_topics_no_repeats(generic[::-1], 5)
        self.assertEqual(group["best_doc"], generic[0])

    def test_group_before_cutoff_and_keep_late_sources(self):
        extra = [doc("ML26001A001", "Notice of Violation"),
                 doc("ML26001A002", "Request for an Exemption"),
                 doc("ML26001A003", "Meeting Agenda")]
        docs = PICKS[:4] + extra + PICKS[4:] * 2
        topics = cli._top_topics_no_repeats(docs, 5)
        self.assertEqual(len(topics), 5)
        self.assertEqual([t["best_doc"] for t in topics[3:]], extra[:2])
        self.assertEqual(topics[:1], cli._top_topics_no_repeats(docs, 1))
        self.assertEqual(topics[0]["urls"], LINKS)
        self.assertEqual(cli._top_topics_no_repeats(docs, 0), [])

    def test_conflicting_docket_sets_never_bridge(self):
        docs = [*MEMBERS, doc("ML26001A004", CALLAWAY, [DOCKET, "05000382"])]
        for order in itertools.permutations(docs):
            groups = cli._top_topics_no_repeats(list(order), 5)
            self.assertEqual([t["accessions"] for t in groups],
                             [["ML26001A004"], ["ML26349A960"], ["ML26349A961", "ML26349A963"]])
            self.assertEqual(groups[1]["dockets"], [])

    def test_ordered_docket_metadata_and_spelling_variants(self):
        docs = [doc("ML26001A005", CALLAWAY, "05000382,05000483"),
                doc("ML26001A006", "SUBMITTAL  OF " + CALLAWAY.replace("LER", "Licensee Event Report"),
                    [DOCKET, "05000382", DOCKET])]
        groups = cli._top_topics_no_repeats(docs, 5)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["dockets"], ["05000382", DOCKET])

    def test_site_unit_subject_and_revisions_survive_both_stages(self):
        variants = [
            CALLAWAY, CALLAWAY.replace("Callaway", "Other"),
            CALLAWAY.replace("No. 1", "No. 2"), CALLAWAY.replace("Bus", "Transformer"),
            CALLAWAY.replace("-00 ", "-01 "), CALLAWAY.replace("-001-", "-002-"),
            CALLAWAY.replace("2026", "2025"), CALLAWAY + " Revision 1",
            CALLAWAY + " Revision 2", CALLAWAY + " Supplement 1",
            CALLAWAY + " Corrected Copy", "Meeting on " + CALLAWAY,
        ]
        for suffix in ("", " EPID L-2026-LLM-0001", " NEI 12-34"):
            docs = [dict(doc(f"ML26001B{i:03}", title + suffix), ProjectNumber="shared")
                    for i, title in enumerate(variants)]
            with self.subTest(suffix=suffix):
                groups = cli._top_topics_no_repeats(docs, len(docs))
                self.assertEqual(len(groups), len(docs))
                for topic in groups:
                    self.assertEqual(topic["review"], classify_title(topic["best_doc"]["DocumentTitle"]))

    def test_no_guess_from_bare_number_or_weak_context(self):
        for title in ("LER 2026-001-00", "LER 2026-001-00 for Unit 1, Trip",
                      "LER 2026-001 for Callaway Plant, Unit 1, Trip", "Annual Report"):
            docs = [doc("ML26001A001", title, []), doc("ML26001A002", "Submittal of " + title)]
            self.assertEqual(len(cli._top_topics_no_repeats(docs, 5)), 2)
        bare = [doc(acc, "LER 2026-001-00", []) for acc in ("ML26001A001", "ML26001A002")]
        self.assertEqual(len(cli._top_topics_no_repeats(bare, 5)), 2)

    def test_multiple_sources_per_accession_and_missing_url(self):
        alternate = dict(PICKS[0], Url=PICKS[0]["Url"].replace(".html", ".pdf"))
        missing = dict(PICKS[4], Url="")
        docs = [alternate, PICKS[0], missing, PICKS[1]]
        group, = cli._top_topics_no_repeats(docs, 5)
        self.assertEqual(group["urls"], [PICKS[1]["Url"], PICKS[0]["Url"], alternate["Url"]])
        self.assertEqual(group["accessions"], [m["AccessionNumber"] for m in MEMBERS])
        self.assertEqual([group], cli._top_topics_no_repeats(docs[::-1], 5))

    def test_no_docket_inference_from_multiple_facilities(self):
        docs = [PICKS[0], doc("ML26001A005", CALLAWAY, ["05000382", DOCKET])]
        self.assertEqual(len(cli._top_topics_no_repeats(docs, 5)), 2)
        other = doc("ML26001A006", CALLAWAY.replace("Callaway", "Other"), "05000382")
        self.assertEqual(len(cli._top_topics_no_repeats([*MEMBERS, other], 5)), 2)

    def test_non_ler_fingerprints_keep_urls_and_review_winner(self):
        for suffix, project in ((" EPID L-2026-LLM-0001", ""), (" NEI 12-34", ""), ("", "shared")):
            docs = [dict(doc("ML26001A001", "Cover letter" + suffix), ProjectNumber=project),
                    dict(doc("ML26001A002", "Order Approving Transfer of Licenses" + suffix),
                         ProjectNumber=project)]
            group, = cli._top_topics_no_repeats(docs, 1)
            self.assertEqual(group["best_doc"], docs[1])
            self.assertEqual(group["urls"], [docs[1]["Url"], docs[0]["Url"]])

    def test_cli_export_preserves_source_and_review_fields(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "APSClient") as client, \
                patch.object(cli, "ensure_cache_dir", return_value=Path(tmp)), \
                redirect_stdout(io.StringIO()) as output:
            client.return_value.fetch_docs_added_on_date.side_effect = [([], None), ([], None), (PICKS, None)]
            args = cli.build_parser().parse_args(["--date", "2026-12-25", "--export-json",
                                                  "--export-dir", tmp, "run"])
            self.assertEqual(cli.cmd_run(args), 0)
            data = json.loads((Path(tmp) / "latest.run.json").read_text())
            self.assertEqual(data["used_date"], "2026-12-23")
            self.assertEqual(data["summary"], {"docs_total_for_used_date": 5, "topics_returned": 3})
            self.assertEqual(data["review_metadata"]["selection_method"], "review_priority")
            self.assertEqual([t["rank"] for t in data["topics"]], [1, 2, 3])
            family = data["topics"][0]
            self.assertEqual(family["best_accession"], "ML26349A963")
            self.assertEqual(family["dockets"], [DOCKET])
            self.assertEqual(family["urls"], LINKS)
            self.assertEqual(family["review"], classify_title(CALLAWAY))
            self.assertEqual((family["score"], family["severity"], family["hits"]), (0, "LOW", []))
            for row in PICKS:
                self.assertIn(row["Url"], output.getvalue())
