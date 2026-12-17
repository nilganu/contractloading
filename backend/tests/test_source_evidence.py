"""Offline regression tests for the addressed reader and review-only gate.

Runnable via pytest or the Python standard-library unittest runner; no API
keys, network calls, or model outputs are required.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock
import zipfile

import openpyxl
from app.extraction.azure_reader import layout_to_view
from app.extraction.canonical import (AmountSource, ContractExtraction, ExtractionNote,
    HotelExtraction, HotelMetadata, MealPlanEntry, Rate, RoomType, Season)
from app.extraction.grounding import add_grounding_notes, source_evidence_issues, ungrounded_amounts
from app.extraction.reader import read_excel, SourceView
from app.extraction.source_cells import SourceCell, contexts
from app.services.bundle import build_bundle
from app.config import get_settings


class SourceEvidenceTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'rates.xlsx'
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Hotel A'
        for row in [
            ['Room', 'Low', 'High'],
            [None, '2026-01-01', '2026-06-01'],
            [None, '2026-05-31', '2026-12-31'],
            ['Deluxe Double', 100, 150],
            ['Superior Double', 120, 180],
        ]:
            ws.append(row)
        ws['B6'] = '=40+60'  # deliberately missing cache
        ws['B7'] = 999
        ws['B7'].font = openpyxl.styles.Font(strike=True)
        wb.save(self.path)
        self.view = read_excel(self.path)

    def extraction(self, price=100, cell='Hotel A!B4'):
        def ref(field, location):
            return AmountSource(field=field, cell_id=f'Hotel A!{location}')
        return ContractExtraction(source_filename='rates.xlsx', is_multi_hotel=False,
          detected_rate_type='Per Room Per Night', supplements=[], notes=[], hotels=[
            HotelExtraction(metadata=HotelMetadata(name='Hotel A', currency='USD'),
                rooms=[RoomType(name='Deluxe'), RoomType(name='Superior')],
                seasons=[Season(label='Low', start_date='2026-01-01', end_date='2026-05-31',
                            source_cells=[ref('start_date','B2'), ref('end_date','B3')]),
                         Season(label='High', start_date='2026-06-01', end_date='2026-12-31',
                            source_cells=[ref('start_date','C2'), ref('end_date','C3')])],
                meal_plans=[MealPlanEntry(code='RO', canonical='Room only')],
                rates=[Rate(room_name='Deluxe', season_label='Low', meal_code='RO', dbl=price,
                            source_cells=[AmountSource(field='dbl', cell_id=cell)])], child_policy=[])
          ])

    def test_valid_exact_source_and_headers(self):
        issues = source_evidence_issues(self.extraction(), self.view)
        self.assertFalse([x for _, x in issues if 'Deluxe / Low' in x or 'Season verification' in x], issues)

    def test_matching_number_wrong_room_and_season(self):
        extraction = self.extraction(180, 'Hotel A!C5')
        self.assertEqual(ungrounded_amounts(extraction, self.view), [])  # old check passes
        issues = source_evidence_issues(extraction, self.view)
        self.assertTrue(any('do not uniquely establish this room and season' in x for _, x in issues), issues)

    def test_same_value_wrong_address_and_missing_reference(self):
        extraction = self.extraction(100, 'Hotel A!B5')
        self.assertTrue(any('not the exact active literal' in x for _, x in source_evidence_issues(extraction, self.view)))
        extraction.hotels[0].rates[0].source_cells = None
        self.assertTrue(any('missing or conflicting cell reference' in x for _, x in source_evidence_issues(extraction, self.view)))

    def test_cancelled_zero_and_uncached_formula(self):
        self.assertIsNone(self.view.cells['Hotel A!B6'].amount())
        self.assertIsNone(self.view.cells['Hotel A!B7'].amount())
        self.assertTrue(any('no cached result' in w for w in self.view.warnings))
        self.assertTrue(any('not the exact active literal 0' in x for _,x in source_evidence_issues(self.extraction(0), self.view)))

    def test_wrong_season_date_is_not_verified(self):
        extraction = self.extraction()
        extraction.hotels[0].seasons[0].end_date = '2026-12-31'
        self.assertTrue(any('no unambiguous, exact source date' in x for _, x in source_evidence_issues(extraction, self.view)))

    def test_missing_source_fails_review_instead_of_passing(self):
        issues = source_evidence_issues(self.extraction(), None)
        self.assertTrue(any('no addressed source cells' in x for _,x in issues))

    def test_mixed_unread_pages_keep_checks(self):
        extraction = self.extraction(5000)
        view = SourceView('text', '100', numbers={100}, unread_pages=[2])
        self.assertEqual(add_grounding_notes(extraction, view), 1)
        self.assertTrue(any('not found in the source' in n.note for n in extraction.notes))

    def test_azure_spans_source_ids_and_page_slicing(self):
        result = {'content':'test', 'pages':[{'pageNumber': 1, 'spans':[{'offset':0,'length':4}]},{'pageNumber':2}],
          'tables':[{'cells':[{'rowIndex':0,'columnIndex':0,'content':'Low', 'columnSpan':2, 'kind':'columnHeader','boundingRegions':[{'pageNumber':1}]},
                  {'rowIndex':1,'columnIndex':1,'content':'$100.00', 'rowSpan':2,'boundingRegions':[{'pageNumber':1,'polygon':[1,2,3,4,5,6,7,8]}]}]},
                    {'cells':[{'rowIndex':0,'columnIndex':0,'content':'$200.00','boundingRegions':[{'pageNumber':2}]}]}]}
        view = layout_to_view(result, 'test.pdf')
        target = view.cells['P1:T1:R2:C2']
        self.assertEqual(target.row_span, 2)
        self.assertEqual(target.polygon, (1,2,3,4,5,6,7,8))
        self.assertIn('Low', contexts(target, view.cells.values())[1])
        self.assertIn('P1:T1:R2:C2', view.text)
        self.assertEqual(set(view.slice_pages([2]).cells), {'P2:T2:R1:C1'})

    def test_azure_truncated_pdf_recovers_missing_page_ranges(self):
        from app.extraction.azure_reader import read_with_azure
        from pypdf import PdfWriter
        path = Path(self.temp.name) / 'five.pdf'
        writer = PdfWriter()
        for _ in range(5):
            writer.add_blank_page(width=100, height=100)
        writer.write(path)

        def result(pages):
            return {'content': 'rate', 'pages': [{'pageNumber': p, 'lines': [{'content': 'rate'}]} for p in pages],
                    'tables': [{'cells': [{'rowIndex': 0, 'columnIndex': 0, 'content': str(p * 100),
                                          'boundingRegions': [{'pageNumber': p}]}]} for p in pages]}
        with mock.patch('app.extraction.azure_reader.analyze_layout', side_effect=[result([1, 2]), result([3, 4]), result([5])]) as calls:
            view = read_with_azure(path)
        self.assertEqual([c.kwargs.get('pages') for c in calls.call_args_list], [None, '3,4', '5'])
        self.assertEqual(set(view.page_texts), {1,2,3,4,5})
        self.assertEqual(view.unread_pages, [])
        self.assertEqual(set(view.cells), {'P1:T1:R1:C1','P2:T2:R1:C1','P3:T3:R1:C1','P4:T4:R1:C1','P5:T5:R1:C1'})

    def test_azure_missing_pages_remain_unread_after_failed_recovery(self):
        from app.extraction.azure_reader import read_with_azure
        from pypdf import PdfWriter
        path = Path(self.temp.name) / 'three.pdf'
        writer = PdfWriter()
        for _ in range(3):
            writer.add_blank_page(width=100, height=100)
        writer.write(path)
        result = {'content': 'text', 'pages': [{'pageNumber': p,'lines':[{'content':'text'}]} for p in (1,2)]}
        with mock.patch('app.extraction.azure_reader.analyze_layout', side_effect=[result, RuntimeError('request failed')]):
            view = read_with_azure(path)
        self.assertEqual(view.unread_pages, [3])
        self.assertTrue(any('coverage incomplete' in w for w in view.warnings))

    def test_locale_and_percent_literals(self):
        from decimal import Decimal
        def cell(content):
            return SourceCell('x','sheet',1,1,content)
        self.assertEqual(cell('USD 1,234.50').amount(), Decimal('1234.50'))
        self.assertEqual(cell('€1.234,50').amount(), Decimal('1234.50'))
        self.assertIsNone(cell('1,250').amount())
        self.assertIsNone(cell('50%').amount())
        self.assertEqual(cell('50%').amount(True), Decimal(50))
        self.assertIsNone(cell('NA').amount())
        self.assertEqual(cell('Free').amount(), Decimal(0))

    def test_strict_mode_withholds_import_workbooks(self):
        extraction = self.extraction()
        extraction.notes.append(ExtractionNote(category='Source ambiguity', note='wrong room source', hotel_name='Hotel A'))
        with mock.patch('app.services.bundle.orchestrate_extraction',return_value=extraction), mock.patch.object(get_settings(),'strict_source_validation',True):
            archive = build_bundle(self.path, 'rates.xlsx', Path(self.temp.name)/'exports')
        with zipfile.ZipFile(archive) as zf:
            self.assertIn('REVIEW-REQUIRED.txt', zf.namelist())
            self.assertIn('rates-review-notes.xlsx', zf.namelist())
            self.assertIn('rates-canonical-review.json', zf.namelist())
            self.assertNotIn('rates-moonstride.xlsx', zf.namelist())
            self.assertNotIn('rates-supplements.xlsx', zf.namelist())

    def test_focused_retry_replaces_only_independently_verified_field(self):
        from app.extraction.orchestrator import _retry_unverified_rate_sources
        original = self.extraction(180, 'Hotel A!C5')
        patch = self.extraction(100, 'Hotel A!B4')
        patch.hotels[0].rates[0].sgl = 999  # not a requested correction
        with mock.patch.object(get_settings(), 'source_evidence_retry', True), mock.patch('app.extraction.orchestrator.parse_extraction_with_file', return_value=patch) as call:
            _retry_unverified_rate_sources(None, [], 'rates.xlsx', {}, original, self.view)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(original.hotels[0].rates[0].dbl, 100)
        self.assertIsNone(original.hotels[0].rates[0].sgl)

    def test_focused_retry_does_not_accept_wrong_source(self):
        from app.extraction.orchestrator import _retry_unverified_rate_sources
        original = self.extraction(180, 'Hotel A!C5')
        patch = self.extraction(120, 'Hotel A!B5')
        with mock.patch.object(get_settings(), 'source_evidence_retry', True), mock.patch('app.extraction.orchestrator.parse_extraction_with_file', return_value=patch):
            _retry_unverified_rate_sources(None, [], 'rates.xlsx', {}, original, self.view)
        self.assertEqual(original.hotels[0].rates[0].dbl, 180)
        self.assertTrue(source_evidence_issues(original, self.view))

    def test_independent_verifier_findings_are_retained(self):
        from app.extraction.orchestrator import _verify_and_retry_supplements
        from app.extraction.verifier import VerifierReport, VerifierFinding
        original = self.extraction()
        report = VerifierReport(hotel_name='Hotel A', findings=[VerifierFinding(finding_kind='WRONG_VALUE', severity='error', field_path='rates[0].dbl', observation='wrong occupancy')])
        with mock.patch('app.extraction.orchestrator.verify_hotel', return_value=report):
            result = _verify_and_retry_supplements(None, [], self.path, 'Hotel A', {}, original)
        self.assertTrue(any(n.category == 'Source ambiguity' and 'WRONG_VALUE' in n.note for n in result.notes))

    def test_missing_child_and_policy_retry_is_scoped_and_keeps_review(self):
        from app.extraction.orchestrator import _verify_and_retry_supplements
        from app.extraction.verifier import VerifierReport, VerifierFinding
        from app.extraction.canonical import ChildAgeBand, Supplement
        original = self.extraction()
        patch = self.extraction()
        band = ChildAgeBand(age_from=3, age_to=11, value_type="amount", value=20)
        patch.hotels[0].child_policy = [band, band]
        patch.supplements = [Supplement(name="Wrong hotel charge", hotel_name="Hotel B",
                                       kind="gala_dinner", charge_type="Per Person Per Night",
                                       calculation_method="Standard", traveler_type="Adult", supplier_cost=75)]
        patch.notes = [
            ExtractionNote(category="Cancellation", note="Within 3 days: 50 percent", hotel_name="Hotel A"),
            ExtractionNote(category="Special offer", note="Wrong hotel", hotel_name="Hotel B"),
        ]
        report = VerifierReport(hotel_name="Hotel A", findings=[
            VerifierFinding(finding_kind="MISSING_CHILD_BAND", severity="error", field_path="child_policy", observation="missing age band"),
            VerifierFinding(finding_kind="MISSING_SUPPLEMENT", severity="error", field_path="supplements", observation="missing gala", missing_supplement_name="Gala"),
            VerifierFinding(finding_kind="OTHER", severity="error", field_path="notes", observation="missing cancellation"),
        ])
        with mock.patch("app.extraction.orchestrator.verify_hotel", return_value=report), mock.patch("app.extraction.orchestrator.parse_extraction_with_file", return_value=patch) as retry:
            result = _verify_and_retry_supplements(None, [], self.path, "Hotel A", {}, original)
        retry.assert_called_once()
        self.assertEqual(len(result.hotels[0].child_policy), 1)
        self.assertEqual(result.supplements, [])
        self.assertTrue(any(n.category == "Cancellation" for n in result.notes))
        self.assertFalse(any(n.hotel_name == "Hotel B" for n in result.notes))
        self.assertTrue(any(n.category == "Source ambiguity" for n in result.notes))

    def test_partial_multi_hotel_failure_is_not_silently_dropped(self):
        from app.extraction.orchestrator import _orchestrate
        from app.extraction.outline import DocumentOutline, HotelOutlineEntry
        outline = DocumentOutline(is_multi_hotel=True, hotels=[HotelOutlineEntry(name='Hotel A'),HotelOutlineEntry(name='Hotel B')])
        def extract(client, path, hotel, directory, options, view):
            if hotel.name == 'Hotel B':
                raise RuntimeError('mock read failure')
            return self.extraction()
        with mock.patch('app.extraction.orchestrator._make_openai_client',return_value=None), mock.patch('app.extraction.orchestrator.outline_excel_locally',return_value=outline), mock.patch('app.extraction.orchestrator._extract_one_hotel',side_effect=extract):
            result = _orchestrate(self.path)
        self.assertEqual(len(result.hotels), 1)
        self.assertTrue(any(n.hotel_name=='Hotel B' and 'incomplete' in n.note for n in result.notes))
