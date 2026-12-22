from django.core.management.base import BaseCommand, CommandError

from apps.payments.reconciliation import run_financial_integrity_audit


class Command(BaseCommand):
    help = "Verify balance-sheet conservation, credit history, receipts, and refund vouchers."

    def handle(self, *args, **options) -> None:
        result = run_financial_integrity_audit()
        self.stdout.write(f"Admissions checked: {result.admissions_checked}")
        self.stdout.write(f"Total posted payments: {result.total_posted_payments:.2f}")
        self.stdout.write(f"Total approved refunds: {result.total_approved_refunds:.2f}")
        self.stdout.write(f"Net cash retained: {result.net_cash_retained:.2f}")

        if result.issues:
            for issue in result.issues:
                self.stderr.write(
                    f"[{issue.code}] Admission #{issue.admission_id} "
                    f"({issue.student_id} / {issue.centre_code}): {issue.message}"
                )
            raise CommandError(
                f"Financial integrity audit failed with {len(result.issues)} issue(s)."
            )

        self.stdout.write(self.style.SUCCESS("Financial integrity audit passed: books balanced."))
