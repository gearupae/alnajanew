from django.test import SimpleTestCase

from apps.sales.invoice_terms import strip_trailing_company_signoff


class StripCompanySignoffTests(SimpleTestCase):
    def test_removes_trailing_company_line(self):
        text = (
            'BANK SWIFT CODE: ADCBAEAA\n'
            'Thanks,\n'
            'with Best Regards\n'
            'AL NAJAH PIPELINE INSTLLATION'
        )
        out = strip_trailing_company_signoff(text, 'AL NAJAH PIPELINE INSTALLATION')
        self.assertTrue(out.endswith('with Best Regards'))
        self.assertNotIn('INSTLLATION', out)

    def test_keeps_bank_title_line(self):
        text = (
            'TITLE: AL NAJAH PIPE LINE INSTALLATION\n'
            'ACCOUNT NUMBER: 14211374820001\n'
            'Thanks,\n'
            'AL NAJAH PIPELINE INSTALLATION'
        )
        out = strip_trailing_company_signoff(text, 'Al Najah')
        self.assertIn('TITLE: AL NAJAH PIPE LINE INSTALLATION', out)
        self.assertTrue(out.endswith('Thanks,'))
