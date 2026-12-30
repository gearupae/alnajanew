"""
Al Najah go-live: flush demo/transactional data and load the real opening position.

What it does (single DB transaction):
  1. FLUSH  all transactional & party data: accounting (journals, payments, VAT,
     bank recs, budgets, opening balances, chart of accounts + mappings), sales,
     purchase, inventory items/stock, projects, service requests, property,
     advances, contracts, fixed-asset register, employees and all HR records
     hanging off them, customers, vendors, notifications.
  2. KEEP   configuration: users, roles & permissions, company settings, number
     series, approval setup, departments, designations, leave types, holidays,
     payroll/attendance settings, payroll templates, document types, contract
     types, asset categories, warehouses, item categories/groups, storage
     locations, fiscal years, tax codes, exchange rates, fleet vehicles, and
     company/vehicle documents.
  3. LOAD   from the go-live bundle (JSON built from the client's files):
       - Chart of accounts (hierarchical) + account mappings + tax-code accounts
       - Bank accounts (ADCB, Mashreq)
       - Customers, vendors, employees (+ passport / EID / driving-licence expiry)
       - Item master + opening stock (valued at the stock sheet's unit prices)
       - Opening balances from the trial balance as at the bundle's as_of_date:
         one GL entry + one AR entry per customer + one AP entry per vendor,
         all posted (source = opening_balance) and balanced through
         Opening Balance Equity, which nets to zero.
  4. VERIFY GL balance per account == trial balance; stock value == inventory GL.

Safety: runs as a DRY RUN by default (everything is executed, verified and then
rolled back). Pass --commit to keep the changes. Take a DB backup first.

Usage:
  python manage.py alnajah_go_live --data /path/alnajah_go_live_bundle.json
  python manage.py alnajah_go_live --data /path/alnajah_go_live_bundle.json --commit
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Sum
from django.db.models.signals import post_save

TWO = Decimal('0.01')

# --------------------------------------------------------------------------------------
# Data classification. Every model in the project apps must be in exactly one list so a
# newly added model can never be silently skipped or wiped.
# --------------------------------------------------------------------------------------
PROJECT_APPS = {
    'core', 'settings_app', 'service_request', 'crm', 'sales', 'purchase', 'inventory',
    'stock_take', 'finance', 'projects', 'hr', 'documents', 'assets', 'property',
    'contracts', 'fleet', 'advances', 'reports', 'scan_api',
}

FLUSH_MODELS = [
    # settings
    'settings_app.Notification',
    # service requests
    'service_request.ServiceRequest', 'service_request.ServiceRequestItem',
    'service_request.ServiceRequestAttachment', 'service_request.ServiceOrder',
    # CRM / customers
    'crm.Customer', 'crm.CrmOpportunityUpdate', 'crm.CustomerPublicUpload',
    # sales
    'sales.Estimate', 'sales.EstimateRevisionSnapshot', 'sales.EstimateProformaInvoice',
    'sales.EstimateItem', 'sales.Invoice', 'sales.InvoiceItem', 'sales.SalesCreditNote',
    'sales.SalesCreditNoteItem', 'sales.CreditNote', 'sales.CreditNoteLine',
    # purchase / vendors
    'purchase.Vendor', 'purchase.PurchaseRequest', 'purchase.PurchaseRequestItem',
    'purchase.PurchaseRequestAttachment', 'purchase.PurchaseOrder', 'purchase.PurchaseOrderItem',
    'purchase.PurchaseOrderReceipt', 'purchase.PurchaseOrderReceiptLine',
    'purchase.ItemPurchaseReceiptHistory', 'purchase.VendorBill', 'purchase.VendorBillAttachment',
    'purchase.VendorBillItem', 'purchase.PurchaseCreditNote', 'purchase.PurchaseCreditNoteItem',
    'purchase.DebitNote', 'purchase.DebitNoteLine', 'purchase.ExpenseClaim',
    'purchase.ExpenseClaimItem', 'purchase.RecurringExpense', 'purchase.RecurringExpenseLog',
    # inventory
    'inventory.ItemGroupMembership', 'inventory.Item', 'inventory.ConditionLog',
    'inventory.ItemSerialNumber', 'inventory.Stock', 'inventory.StockMovement',
    'inventory.ConsumableRequest', 'inventory.ConsumableRequestItem',
    'inventory.ConsumableRequestAttachment',
    'stock_take.StockTakeSession', 'stock_take.StockTakeLine', 'stock_take.StockTakeScanLog',
    'stock_take.StockTakeUnknownScan',
    # finance (chart of accounts is rebuilt)
    'finance.JournalEntry', 'finance.JournalEntryLine', 'finance.BankAccount', 'finance.PettyCash',
    'finance.PettyCashExpense', 'finance.PettyCashReplenishment', 'finance.Payment',
    'finance.ExpenseClaim', 'finance.ExpenseItem', 'finance.VATReturn',
    'finance.CorporateTaxComputation', 'finance.Budget', 'finance.BudgetLine',
    'finance.BankTransfer', 'finance.BankStatement', 'finance.BankStatementLine',
    'finance.BankReconciliation', 'finance.ReconciliationItem', 'finance.OpeningBalanceEntry',
    'finance.OpeningBalanceLine', 'finance.WriteOff', 'finance.FXRevaluation',
    'finance.FXRevaluationLine', 'finance.AccountMapping', 'finance.Account',
    # projects
    'projects.Project', 'projects.Task', 'projects.ProjectItemLine', 'projects.ProjectItemDelivery',
    'projects.ProjectItemReturn', 'projects.ProjectGatepass', 'projects.ProjectExpense',
    'projects.ProjectPublicUpload', 'projects.ProjectInvoice',
    # HR: employees and everything hanging off them
    'hr.Employee', 'hr.LeaveBalance', 'hr.LeaveRequest', 'hr.Payroll', 'hr.EmployeeHRProfile',
    'hr.AttendanceRecord', 'hr.AttendanceSummary', 'hr.PayrollAllowanceLine',
    'hr.EmployeeAdvance', 'hr.AdvanceRepayment', 'hr.PayrollDeductionLine',
    'hr.PayrollEmployerContribution', 'hr.UAECompliance', 'hr.KSACompliance',
    'hr.GratuityRecord', 'hr.GratuitySnapshot', 'hr.GOSIRecord', 'hr.EmployeeHolding',
    'hr.EmployeeBankDetail', 'hr.WPSRecord', 'hr.WPSMonthlyFile',
    # fixed-asset register (GL value comes from the opening balance)
    'assets.FixedAsset', 'assets.DepreciationBatchRun', 'assets.AssetDepreciation',
    # property module (PDCs, tenants, leases, rent invoices)
    'property.Property', 'property.Unit', 'property.Tenant', 'property.Lease',
    'property.PDCCheque', 'property.PDCBankMatch', 'property.PDCAllocation',
    'property.PDCAllocationLine', 'property.AmbiguousMatchLog',
    'property.RentInvoice', 'property.SecurityDeposit',
    # contracts & advances
    'contracts.Contract', 'contracts.ContractAttachment',
    'advances.CustomerAdvance', 'advances.CustomerAdvanceApplication', 'advances.VendorAdvance',
    'advances.VendorAdvanceApplication', 'advances.SecurityChequeOutward',
]

KEEP_MODELS = {
    'settings_app.Role', 'settings_app.Permission', 'settings_app.RolePermission',
    'settings_app.ModulePermission', 'settings_app.UserRole', 'settings_app.UserProfile',
    'settings_app.Company', 'settings_app.CompanySettings', 'settings_app.ItemSubGroupExpenseType',
    'settings_app.EstimateTextTemplate', 'settings_app.PurchaseOrderTermsTemplate',
    'settings_app.InvoiceTermsTemplate',
    'settings_app.NumberSeries', 'settings_app.AuditLog', 'settings_app.ApprovalWorkflow',
    'settings_app.ApprovalConfiguration', 'settings_app.ApprovalConfigurationLevel',
    'settings_app.ApprovalAuditLog',
    'crm.CrmLeadKanbanStage',
    'inventory.Category', 'inventory.StorageLocation', 'inventory.Warehouse',
    'inventory.ItemBaseGroup', 'inventory.ItemGroup',
    'finance.FiscalYear', 'finance.AccountingPeriod', 'finance.TaxCode', 'finance.ExchangeRate',
    'finance.AccountingSettings',
    'hr.Department', 'hr.Designation', 'hr.LeaveType', 'hr.PayrollSettings',
    'hr.AttendanceSettings', 'hr.Holiday', 'hr.PayrollTemplate',
    'documents.DocumentType', 'documents.Document',  # Document: employee/customer/vendor rows flushed
    'assets.AssetCategory', 'contracts.ContractType',
    'fleet.Vehicle', 'fleet.VehicleOtherDocument',
}
PARTY_DOCUMENT_ENTITY_TYPES = ('employee', 'customer', 'vendor')

# --------------------------------------------------------------------------------------
# Chart of accounts: (code, name, type, category, parent, flags)
# flags: cash (cash/bank), contra, overdraft
# --------------------------------------------------------------------------------------
A, L, E, I, X = 'asset', 'liability', 'equity', 'income', 'expense'
CHART = [
    # ---------------- Assets
    ('1000', 'Current Assets', A, 'other_current_assets', None, ''),
    ('1001', 'Cash & Bank', A, 'cash_bank', '1000', ''),
    ('1010', 'Cash in Hand', A, 'cash_bank', '1001', 'cash'),
    ('1020', 'Petty Cash – Sweatha', A, 'cash_bank', '1001', 'cash'),
    ('1030', 'ADCB Bank – Current Account', A, 'cash_bank', '1001', 'cash'),
    ('1035', 'Mashreq Bank – Current Account', A, 'cash_bank', '1001', 'cash'),
    ('1050', 'PDC / Cheques in Hand', A, 'other_current_assets', '1000', ''),
    ('1100', 'Accounts Receivable – Trade', A, 'trade_receivables', '1000', ''),
    ('1110', 'Retention Receivable', A, 'other_current_assets', '1000', ''),
    ('1120', 'Accrued Revenue (unbilled)', A, 'other_current_assets', '1000', ''),
    ('1130', 'Allowance for Doubtful Debts', A, 'trade_receivables', '1000', 'contra'),
    ('1140', 'Work in Progress – Projects', A, 'other_current_assets', '1000', ''),
    ('1200', 'Input VAT – Recoverable (5%)', A, 'tax_receivables', '1000', ''),
    ('1210', 'Advances to Suppliers', A, 'other_current_assets', '1000', ''),
    ('1220', 'Prepaid Expenses', A, 'prepaid', '1000', ''),
    ('1221', 'Prepaid License Expenses', A, 'prepaid', '1220', ''),
    ('1222', 'Prepaid Rent', A, 'prepaid', '1220', ''),
    ('1223', 'Prepaid Visa Expenses', A, 'prepaid', '1220', ''),
    ('1224', 'Prepaid Expenses – Other', A, 'prepaid', '1220', ''),
    ('1230', 'Employee Salary Advances', A, 'other_current_assets', '1000', ''),
    ('1240', 'Deposits (FEWA, utility, tender)', A, 'other_current_assets', '1000', ''),
    ('1300', 'Inventory – Stock in Trade', A, 'inventory', '1000', ''),
    ('1340', 'Goods in Transit', A, 'inventory', '1000', ''),
    ('1350', 'Inventory Provision / Adjustment', A, 'inventory', '1000', 'contra'),
    ('1500', 'Fixed Assets', A, 'fixed_other', None, ''),
    ('1505', 'Furniture, Fixtures & Appliances', A, 'fixed_furniture', '1500', ''),
    ('1510', 'Office Equipment & Mobile Phones', A, 'fixed_other', '1500', ''),
    ('1520', 'Computers & IT Equipment', A, 'fixed_it', '1500', ''),
    ('1530', 'Tools, Machinery & Equipment', A, 'fixed_other', '1500', ''),
    ('1540', 'Motor Vehicles', A, 'fixed_vehicles', '1500', ''),
    ('1600', 'Accumulated Depreciation', A, 'accum_depreciation', '1500', 'contra'),
    ('1700', 'Intangible Assets – Software', A, 'intangible', '1500', ''),
    # ---------------- Liabilities
    ('2000', 'Current Liabilities', L, 'other_current_liabilities', None, ''),
    ('2010', 'Accounts Payable – Trade', L, 'trade_payables', '2000', ''),
    ('2020', 'Accrued Expenses', L, 'accrued_liabilities', '2000', ''),
    ('2025', 'GR/IR Clearing (Goods Received Not Invoiced)', L, 'other_current_liabilities', '2000', ''),
    ('2028', 'Fixed Asset (Capex) Clearing', L, 'other_current_liabilities', '2000', ''),
    ('2040', 'Credit Cards', L, 'other_current_liabilities', '2000', ''),
    ('2041', 'Credit Card – Ayana', L, 'other_current_liabilities', '2040', ''),
    ('2042', 'Credit Card – FAB', L, 'other_current_liabilities', '2040', ''),
    ('2043', 'Credit Card – Lakshmi', L, 'other_current_liabilities', '2040', ''),
    ('2050', 'PDC Issued (Post-dated Cheques)', L, 'other_current_liabilities', '2000', ''),
    ('2060', 'Security Cheques Issued', L, 'other_current_liabilities', '2000', ''),
    ('2100', 'Output VAT – Payable (5%)', L, 'tax_payables', '2000', ''),
    ('2110', 'VAT Control / Settlement Account', L, 'tax_payables', '2000', ''),
    ('2120', 'Corporate Tax Payable', L, 'other_current_liabilities', '2000', ''),
    ('2200', 'Deferred Revenue – AMC', L, 'other_current_liabilities', '2000', ''),
    ('2210', 'Customer Advances / Deposits', L, 'other_current_liabilities', '2000', ''),
    ('2220', 'Retention Payable', L, 'other_current_liabilities', '2000', ''),
    ('2230', 'Employee Expense Claims Payable', L, 'other_current_liabilities', '2000', ''),
    ('2250', 'Pension Payable (GPSSA)', L, 'other_current_liabilities', '2000', ''),
    ('2300', 'Salaries Payable', L, 'accrued_liabilities', '2000', ''),
    ('2310', 'WPS Clearing Account', L, 'other_current_liabilities', '2000', ''),
    ('2320', 'Leave Salary Payable', L, 'accrued_liabilities', '2000', ''),
    ('2900', 'Suspense Account', L, 'other_current_liabilities', '2000', ''),
    ('2500', 'Non-Current Liabilities', L, 'long_term_liabilities', None, ''),
    ('2510', 'End-of-Service Benefits (Gratuity) Provision', L, 'long_term_liabilities', '2500', ''),
    ('2600', 'Bank / Term Loans', L, 'long_term_liabilities', '2500', ''),
    ('2610', 'Lease Liabilities', L, 'long_term_liabilities', '2500', ''),
    ('2620', 'Vehicle Loan', L, 'long_term_liabilities', '2500', ''),
    # ---------------- Equity
    ('3000', "Partners' Equity", E, 'capital', None, ''),
    ('3010', "Partners' Capital", E, 'capital', '3000', ''),
    ('3011', 'Capital – Jayesh', E, 'capital', '3010', ''),
    ('3012', 'Capital – Nikhil', E, 'capital', '3010', ''),
    ('3020', "Partners' Current Accounts", E, 'capital', '3000', ''),
    ('3021', 'Current Account – Jayesh', E, 'capital', '3020', ''),
    ('3022', 'Current Account – Nikhil', E, 'capital', '3020', ''),
    ('3030', 'Retained Earnings', E, 'retained_earnings', '3000', ''),
    ('3040', 'Current Year Profit / Loss', E, 'retained_earnings', '3000', ''),
    ('3060', 'Opening Balance Equity', E, 'capital', '3000', ''),
    # ---------------- Income
    ('4000', 'Revenue', I, 'operating_revenue', None, ''),
    ('4010', 'Material & Equipment Sales', I, 'operating_revenue', '4000', ''),
    ('4020', 'Fire Alarm & Detection Sales', I, 'operating_revenue', '4000', ''),
    ('4030', 'Fire Fighting & Suppression Sales', I, 'operating_revenue', '4000', ''),
    ('4040', 'Gas Detection & Safety Equipment Sales', I, 'operating_revenue', '4000', ''),
    ('4055', 'Sales Returns & Allowances', I, 'operating_revenue', '4000', 'contra'),
    ('4100', 'Installation & Commissioning Revenue – Gas Pipeline', I, 'operating_revenue', '4000', ''),
    ('4110', 'Installation & Commissioning Revenue – Fire Safety', I, 'operating_revenue', '4000', ''),
    ('4200', 'AMC / Maintenance Contract Revenue', I, 'operating_revenue', '4000', ''),
    ('4210', 'Inspection, Testing & Certification Revenue', I, 'operating_revenue', '4000', ''),
    ('4220', 'Refilling & Servicing Revenue', I, 'operating_revenue', '4000', ''),
    ('4300', 'Civil Defense Approval / Liaison Revenue', I, 'operating_revenue', '4000', ''),
    ('4800', 'Other Income', I, 'other_income', None, ''),
    ('4900', 'Other Operating Income', I, 'other_income', '4800', ''),
    ('4910', 'Interest Income', I, 'other_income', '4800', ''),
    ('4920', 'Gain on Disposal of Assets', I, 'other_income', '4800', ''),
    ('4930', 'Discount Received', I, 'other_income', '4800', ''),
    ('4940', 'Foreign Exchange Gain', I, 'other_income', '4800', ''),
    # ---------------- Expenses
    ('5000', 'Direct Costs', X, 'cost_of_sales', None, ''),
    ('5010', 'Cost of Materials / Equipment Sold', X, 'cost_of_sales', '5000', ''),
    ('5040', 'Installation Materials Consumed', X, 'cost_of_sales', '5000', ''),
    ('5085', 'Purchase Returns', X, 'cost_of_sales', '5000', 'contra'),
    ('5100', 'Direct Labour – Technicians', X, 'cost_of_sales', '5000', ''),
    ('5110', 'Subcontractor Costs', X, 'project_costs', '5000', ''),
    ('5120', 'Civil Defense / Third-Party Approval Fees', X, 'project_costs', '5000', ''),
    ('5130', 'Equipment Rental (projects)', X, 'project_costs', '5000', ''),
    ('5140', 'Freight & Clearing – Inward', X, 'cost_of_sales', '5000', ''),
    ('5200', 'Inventory Write-off / Shrinkage', X, 'cost_of_sales', '5000', ''),
    ('6000', 'Operating Expenses', X, 'admin_expense', None, ''),
    ('6010', 'Salaries & Wages', X, 'salary_expense', '6000', ''),
    ('6020', 'Gratuity Expense (EOSB)', X, 'salary_expense', '6000', ''),
    ('6030', 'Leave Salary & Air Ticket', X, 'salary_expense', '6000', ''),
    ('6040', 'Staff Medical Insurance', X, 'salary_expense', '6000', ''),
    ('6050', 'Visa & Labour Card Costs', X, 'salary_expense', '6000', ''),
    ('6060', 'Staff Accommodation', X, 'salary_expense', '6000', ''),
    ('6100', 'Fuel', X, 'admin_expense', '6000', ''),
    ('6110', 'Vehicle Maintenance & Repairs', X, 'admin_expense', '6000', ''),
    ('6120', 'Vehicle Insurance / Registration / Salik / Fines', X, 'admin_expense', '6000', ''),
    ('6200', 'Rent – Office / Warehouse', X, 'rent_expense', '6000', ''),
    ('6210', 'Utilities (Electricity & Water)', X, 'utilities', '6000', ''),
    ('6220', 'Telephone & Internet', X, 'utilities', '6000', ''),
    ('6230', 'Printing & Stationery', X, 'admin_expense', '6000', ''),
    ('6300', 'Advertising & Marketing', X, 'marketing', '6000', ''),
    ('6330', 'Professional & Legal Fees', X, 'admin_expense', '6000', ''),
    ('6340', 'Trade License & Government Fees', X, 'admin_expense', '6000', ''),
    ('6350', 'Bank Charges', X, 'banking_expense', '6000', ''),
    ('6360', 'IT & Software Subscriptions', X, 'admin_expense', '6000', ''),
    ('6400', 'Insurance – General / Liability', X, 'admin_expense', '6000', ''),
    ('6500', 'Depreciation Expense', X, 'depreciation_expense', '6000', ''),
    ('6900', 'Miscellaneous Expenses', X, 'other_expense', '6000', ''),
    ('7000', 'Finance Costs & Other Expenses', X, 'other_expense', None, ''),
    ('7010', 'Interest Expense', X, 'banking_expense', '7000', ''),
    ('7030', 'Foreign Exchange Loss', X, 'other_expense', '7000', ''),
    ('7040', 'Loss on Disposal of Assets', X, 'other_expense', '7000', ''),
    ('7050', 'Corporate Tax Expense', X, 'other_expense', '7000', ''),
]

# transaction_type -> account code (every target must be a leaf account above)
MAPPINGS = {
    'sales_invoice_receivable': '1100', 'sales_invoice_revenue': '4100',
    'sales_invoice_vat': '2100', 'sales_invoice_discount': '4055',
    'customer_receipt': '1030', 'customer_receipt_ar_clear': '1100', 'sales_return': '4055',
    'vendor_bill_payable': '2010', 'vendor_bill_expense': '6900', 'vendor_bill_vat': '1200',
    'vendor_payment': '1030', 'vendor_payment_ap_clear': '2010', 'purchase_return': '5085',
    'expense_claim_expense': '6900', 'expense_claim_vat': '1200', 'expense_claim_payable': '2230',
    'expense_claim_payment': '1030', 'expense_claim_clear': '2230',
    'payroll_salary_expense': '6010', 'payroll_salary_payable': '2300',
    'payroll_gratuity_expense': '6020', 'payroll_gratuity_payable': '2510',
    'payroll_pension_expense': '6010', 'payroll_pension_payable': '2250',
    'payroll_wps_deduction': '2310', 'payroll_payment': '1030', 'payroll_payment_clear': '2300',
    'payroll_employee_advance': '1230', 'payroll_advance_repayment_cash': '1020',
    'bank_charges': '6350', 'bank_interest_income': '4910', 'bank_interest_expense': '7010',
    'bank_transfer': '1030',
    'corporate_tax_expense': '7050', 'corporate_tax_payable': '2120',
    'vat_output': '2100', 'vat_input': '1200', 'vat_payable': '2110',
    'inventory_asset': '1300', 'inventory_cogs': '5010', 'inventory_grn_clearing': '2025',
    'inventory_variance': '5200', 'inventory_damage_expense': '5200',
    'inventory_revaluation': '1350',
    'fixed_asset': '1530', 'fixed_asset_clearing': '2028', 'depreciation_expense': '6500',
    'accumulated_depreciation': '1600', 'gain_on_disposal': '4920', 'loss_on_disposal': '7040',
    'disposal_proceeds': '1030',
    'project_expense': '5110', 'project_revenue': '4100', 'project_expense_clearing': '2020',
    'project_wip': '1140',
    'fx_gain': '4940', 'fx_loss': '7030', 'retained_earnings': '3030',
    'opening_balance_equity': '3060', 'suspense': '2900', 'rounding': '6900',
    'pdc_control': '1050', 'cheques_in_hand': '1050', 'pdc_bounce_charges': '6350',
    'pdc_bounce_income': '4900', 'trade_debtors_property': '1100', 'rental_income': '4900',
    'rental_income_commercial': '4900', 'security_deposit_liability': '2210',
    'security_deposit_forfeit': '4900', 'maintenance_income': '4200',
    'service_charge_income': '4210',
    'customer_advance_liability': '2210', 'vendor_advance_asset': '1210',
    'vendor_security_deposit': '1240', 'security_cheques_payable': '2060',
    'security_cheque_forfeiture': '6900',
    'intercompany_receivable': '1100', 'intercompany_payable': '2010',
}
MAPPING_MODULE = {
    'sales': ('sales_', 'customer_receipt'),
    'purchase': ('vendor_bill', 'vendor_payment', 'purchase_return', 'security_cheque_forfeiture'),
    'expense_claim': ('expense_claim',),
    'payroll': ('payroll',),
    'banking': ('bank_',),
    'inventory': ('inventory_',),
    'property': ('pdc_', 'cheques_in_hand', 'trade_debtors_property', 'rental_income',
                 'security_deposit_', 'maintenance_income', 'service_charge_income'),
}

BANKS = {
    'ADCB': {'name': 'ADCB Bank – Current Account', 'bank_name': 'Abu Dhabi Commercial Bank (ADCB)', 'gl': '1030'},
    'MASHREQ': {'name': 'Mashreq Bank – Current Account', 'bank_name': 'Mashreq Bank', 'gl': '1035'},
    'CASH': {'name': 'Cash in Hand', 'bank_name': 'Cash', 'gl': '1010'},
    'PETTY': {'name': 'Petty Cash – Sweatha', 'bank_name': 'Petty Cash', 'gl': '1020'},
}

# Units the opening-stock import treats as piece counts (fixed for that one-off load).
_GO_LIVE_WHOLE_UNITS = frozenset({
    'pcs', 'pc', 'piece', 'pieces', 'box', 'set', 'pair', 'unit', 'ea', 'each',
})

UNIT_MAP = {
    'nos': 'pcs', 'no': 'pcs', 'pcs': 'pcs', 'length': 'length', 'lengths': 'length', 'l': 'length',
    'mtr': 'm', 'roll': 'roll', 'rolls': 'roll', 'box': 'box', 'boxes': 'box', 'packt': 'pkt',
    'pkt': 'pkt', 'set': 'set', 'pair': 'pair', 'bundle': 'bundle', '': 'pcs',
}

CATEGORY_RULES = [  # first match wins (checked against lower-cased "description size")
    ('Safety & PPE', ('helmet', 'jacket', 'safety belt', 'gloves', 'safety glass', 'fire blanket',
                      'barrier', 'hazard board', 'caution sticker', 'safety scheild')),
    ('Tools & Equipment', ('(tool)', 'machine', 'cutter', 'hammer', 'wrange', 'chisel', 'hack saw',
                           'tripod', 'lazer level', 'gas torch', 'soldering iron', 'cylinder', 'flaring',
                           'walkie', 'wire puller', 'fan', 'diesel can', 'regulator set', 'charging hose')),
    ('Gas & Fire Detection / Alarm', ('detector', 'sensor', 'sounder', 'fire panel', 'control panel',
                                      'fire alarm', 'smoke', 'heat', 'brake glass', 'emergency', 'whether proof',
                                      'weatherproof', 'smartgas')),
    ('Valves', ('valve',)),
    ('Gas Regulators, Hoses & Manifolds', ('regulator', 'manifold', 'hose', 'pigtail', 'solenoid',
                                           'pressure gauge', 'gas ket', 'a/c gas', 'ac gas')),
    ('Pipes', ('pipe', 'c- channel', 'l angle', 'squre tube', 'ms sheet', 'mesh')),
    ('Pipe Fittings – MS', ('ms ',)),
    ('Pipe Fittings – CS', ('cs ', 'reducer cone')),
    ('Pipe Fittings – GI', ('gi ',)),
    ('Brass & Copper Fittings', ('brass', 'copper')),
    ('Cables & Electrical', ('cable', 'rrcable', 'plug', 'switch', 'timer', 'isolator', 'enclosure',
                             'junction', 'push button', 'battery', 'light', 'pvc', 'conduit', 'trunking')),
    ('Clamps, Supports & Fixings', ('clamp', 'clip', 'saddle', 'rod', 'bolt', 'nut', 'screw', 'unifix',
                                    'fix shield', 'flange', 'washer')),
    ('Consumables', ('tape', 'paint', 'wheel', 'blade', 'wax', 'cement', 'form', 'roller', 'waste',
                     'oxide')),
]
NOT_VERIFIED = {'', 'to be verified', 'to verify'}


def join_place(*parts):
    """'City, State' without blanks or a repeated value (case-insensitive)."""
    out = []
    for p in parts:
        p = (p or '').strip(' ,')
        if p and p.lower() not in (o.lower() for o in out):
            out.append(p)
    return ', '.join(out)[:100]


def money(v) -> Decimal:
    return Decimal(str(v)).quantize(TWO, rounding=ROUND_HALF_UP)


class Command(BaseCommand):
    help = 'Flush demo/transactional data and load Al Najah opening data (dry run unless --commit).'

    def add_arguments(self, parser):
        parser.add_argument('--data', required=True, help='Path to alnajah_go_live_bundle.json')
        parser.add_argument('--commit', action='store_true', help='Apply changes (default is a dry run).')
        parser.add_argument('--warehouse', default='', help='Warehouse code for opening stock '
                                                            '(default: first active warehouse).')

    # ---------------------------------------------------------------- entry point
    def handle(self, *args, **opts):
        path = Path(opts['data'])
        if not path.exists():
            raise CommandError(f'Bundle not found: {path}')
        self.bundle = json.loads(path.read_text(encoding='utf-8'))
        self.as_of = date.fromisoformat(self.bundle['as_of_date'])
        self.commit = opts['commit']
        self.warehouse_code = opts['warehouse']
        self.warnings: list[str] = []
        self._check_classification()
        self._check_bundle()

        mode = 'COMMIT' if self.commit else 'DRY RUN (rolled back at the end)'
        self.stdout.write(self.style.WARNING(f'\n=== Al Najah go-live — {mode} — as of {self.as_of} ===\n'))

        from apps.inventory.models import Item
        from apps.inventory.signals import item_regenerate_qr
        post_save.disconnect(item_regenerate_qr, sender=Item)  # QR images regenerated after commit
        try:
            with transaction.atomic():
                self.user = (get_user_model().objects.filter(is_superuser=True, is_active=True)
                             .order_by('pk').first())
                self._flush()
                self._build_coa()
                self._ensure_fiscal_year()
                self._create_banks()
                self._load_customers()
                self._load_vendors()
                self._load_employees()
                self._post_opening_balances()
                self._load_stock()
                self._verify()
                if self.commit:
                    transaction.on_commit(self._regenerate_item_qr)
                else:
                    transaction.set_rollback(True)
        finally:
            post_save.connect(item_regenerate_qr, sender=Item)

        for w in self.warnings:
            self.stdout.write(self.style.WARNING(f'  ! {w}'))
        if self.commit:
            self.stdout.write(self.style.SUCCESS('\nCOMMITTED. Opening data is live.'))
        else:
            self.stdout.write(self.style.SUCCESS('\nDRY RUN OK — nothing was saved. Re-run with --commit to apply.'))

    # ---------------------------------------------------------------- pre-flight checks
    def _check_classification(self):
        flush, keep = set(FLUSH_MODELS), KEEP_MODELS
        assert not (flush & keep), flush & keep
        # unmanaged models are DB views (e.g. property.PDCRegisterEntry) and are never deleted from
        unknown = [m._meta.label for m in apps.get_models()
                   if m._meta.app_label in PROJECT_APPS and m._meta.managed and not m._meta.proxy
                   and m._meta.label not in flush | keep]
        if unknown:
            raise CommandError(f'Models not classified as flush/keep (update this command): {unknown}')
        missing = [lbl for lbl in flush | keep if not self._model_exists(lbl)]
        if missing:
            raise CommandError(f'Classified models not found: {missing}')

    @staticmethod
    def _model_exists(label):
        try:
            apps.get_model(label)
            return True
        except LookupError:
            return False

    def _check_bundle(self):
        tb = self.bundle['trial_balance']
        dr = sum(Decimal(r['debit']) for r in tb)
        cr = sum(Decimal(r['credit']) for r in tb)
        if dr != cr:
            raise CommandError(f'Trial balance not balanced: Dr {dr} / Cr {cr}')
        codes = {c[0] for c in CHART}
        parents = {c[4] for c in CHART if c[4]}
        bad = {r['account_code'] for r in tb} - (codes - parents)
        if bad:
            raise CommandError(f'TB maps to unknown/non-leaf accounts: {bad}')
        bad_map = set(MAPPINGS.values()) - (codes - parents)
        if bad_map:
            raise CommandError(f'Mappings point to unknown/non-leaf accounts: {bad_map}')
        self.tb_total = dr

    # ---------------------------------------------------------------- 1. flush
    def _flush(self):
        from apps.assets.models import AssetCategory
        from apps.documents.models import Document
        from apps.finance.models import TaxCode

        self.stdout.write('1) Flushing transactional / party data')
        if connection.vendor == 'postgresql':
            with connection.cursor() as cur:
                cur.execute('SET CONSTRAINTS ALL DEFERRED')

        # Kept rows that point at accounts being rebuilt
        TaxCode.objects.update(sales_account=None, purchase_account=None)
        AssetCategory.objects.update(asset_account=None, depreciation_expense_account=None,
                                     accumulated_depreciation_account=None)
        n_docs = Document.objects.filter(entity_type__in=PARTY_DOCUMENT_ENTITY_TYPES).count()
        Document.objects.filter(entity_type__in=PARTY_DOCUMENT_ENTITY_TYPES)._raw_delete(connection.alias)
        self.stdout.write(f'   documents.Document (employee/customer/vendor) {n_docs:>6}')

        tables = []
        for label in FLUSH_MODELS:
            model = apps.get_model(label)
            for m2m in model._meta.local_many_to_many:
                through = m2m.remote_field.through
                if through._meta.auto_created:
                    tables.append((f'{label}.{m2m.name} (m2m)', through))
            tables.append((label, model))
        total = 0
        for label, model in tables:
            n = model._base_manager.count()
            total += n
            if n:
                self.stdout.write(f'   {label:<45} {n:>6}')
            model._base_manager.all()._raw_delete(connection.alias)
        self.stdout.write(f'   -> {total} rows removed\n')

    # ---------------------------------------------------------------- 2. chart of accounts
    def _build_coa(self):
        from apps.assets.models import AssetCategory
        from apps.finance.models import Account, AccountMapping, TaxCode

        self.stdout.write('2) Building chart of accounts and mappings')
        self.acct: dict[str, Account] = {}
        for code, name, typ, cat, parent, flags in CHART:
            self.acct[code] = Account.objects.create(
                code=code, name=name, account_type=typ, account_category=cat,
                parent=self.acct[parent] if parent else None,
                is_cash_account='cash' in flags, is_contra_account='contra' in flags,
                is_system=True, is_active=True,
            )
        valid = {c for c, _ in AccountMapping.TRANSACTION_TYPE_CHOICES}
        for ttype, code in MAPPINGS.items():
            if ttype not in valid:
                self.warnings.append(f'Mapping {ttype} not supported by this ERP version; skipped')
                continue
            module = next((m for m, prefixes in MAPPING_MODULE.items()
                           if any(ttype.startswith(p) for p in prefixes)), 'general')
            AccountMapping.objects.create(transaction_type=ttype, module=module,
                                          account=self.acct[code], is_mandatory=True)
        unmapped = valid - set(MAPPINGS)
        if unmapped:
            self.warnings.append(f'Transaction types left unmapped: {sorted(unmapped)}')

        # VAT codes -> VAT accounts
        std = TaxCode.objects.filter(rate__gt=0)
        if not std.exists():
            TaxCode.objects.create(code='VAT5', name='VAT 5% - Standard Rated', tax_type='standard',
                                   rate=Decimal('5.00'), is_default=True)
            std = TaxCode.objects.filter(rate__gt=0)
        std.update(sales_account=self.acct['2100'], purchase_account=self.acct['1200'])

        # Asset categories -> fixed asset accounts
        for cat in AssetCategory.objects.all():
            n = cat.name.lower()
            code = ('1540' if any(k in n for k in ('vehicle', 'car', 'van', 'fleet')) else
                    '1520' if any(k in n for k in ('computer', 'it ', 'laptop', 'it equipment')) else
                    '1505' if any(k in n for k in ('furniture', 'fixture', 'appliance')) else
                    '1700' if any(k in n for k in ('software', 'intangible', 'licen')) else
                    '1510' if any(k in n for k in ('office', 'phone', 'mobile', 'printer')) else
                    '1530')
            cat.asset_account = self.acct[code]
            cat.depreciation_expense_account = self.acct['6500']
            cat.accumulated_depreciation_account = self.acct['1600']
            cat.save(update_fields=['asset_account', 'depreciation_expense_account',
                                    'accumulated_depreciation_account'])
        self.stdout.write(f'   {len(self.acct)} accounts, {AccountMapping.objects.count()} mappings, '
                          f'{std.count()} VAT codes linked, {AssetCategory.objects.count()} asset categories linked\n')

    # ---------------------------------------------------------------- fiscal year
    def _ensure_fiscal_year(self):
        from apps.finance.models import AccountingPeriod, FiscalYear

        fy = FiscalYear.objects.filter(start_date__lte=self.as_of, end_date__gte=self.as_of,
                                       is_active=True).first()
        if not fy:
            fy = FiscalYear.objects.create(name=f'FY {self.as_of.year}',
                                           start_date=date(self.as_of.year, 1, 1),
                                           end_date=date(self.as_of.year, 12, 31))
            self.stdout.write(f'   created fiscal year {fy.name}')
        if fy.is_closed:
            raise CommandError(f'Fiscal year {fy.name} is closed; reopen it before loading opening balances.')
        locked = AccountingPeriod.objects.filter(start_date__lte=self.as_of, end_date__gte=self.as_of,
                                                 is_locked=True).first()
        if locked:
            raise CommandError(f'Accounting period {locked} is locked; unlock it first.')
        self.fy = fy

    # ---------------------------------------------------------------- banks
    def _create_banks(self):
        from apps.finance.models import BankAccount

        self.banks = {}
        for key, b in BANKS.items():
            self.banks[key] = BankAccount.objects.create(
                name=b['name'], bank_name=b['bank_name'], gl_account=self.acct[b['gl']], currency='AED',
            )
        self.stdout.write(f'3) Bank accounts: {", ".join(b.name for b in self.banks.values())} '
                          f'(account number / IBAN to be filled in)')

    # ---------------------------------------------------------------- parties
    def _load_customers(self):
        from apps.crm.models import Customer

        self.customers = {}
        for c in self.bundle['customers']:
            notes = []
            if c.get('secondary_email'):
                notes.append(f"Secondary email: {c['secondary_email']}")
            if c.get('merged_ids'):
                notes.append(f"Merged duplicate record(s): {', '.join(c['merged_ids'])}")
            if c.get('note'):
                notes.append(c['note'])
            phone = c['phone']
            if len(phone) > 20:
                notes.append(f'Phone: {phone}')
                phone = phone[:20]
            is_new = c['source_id'].startswith('NEW:')
            self.customers[c['source_id']] = Customer.objects.create(
                customer_number='' if is_new else c['source_id'],
                name=c['contact'], company=c['company'], email=c['email'], phone=phone,
                address=c['address'], country=c['country'],
                city=join_place(c['city'], c['state']),
                trn=c['trn'][:20], customer_type='customer', status='active',
                business_segment='b2b' if c['trn'] else '', notes='\n'.join(notes),
            )
        self.stdout.write(f'4) Customers: {len(self.customers)}')

    def _load_vendors(self):
        from apps.purchase.models import Vendor

        self.vendors = {}
        for v in self.bundle['vendors']:
            notes = []
            if v['company'] and v['company'].upper() != v['name'].upper():
                notes.append(f"Company: {v['company']}")
            if v.get('note'):
                notes.append(v['note'])
            elif not v['source_id'].startswith('NEW:'):
                notes.append(f"Supplier list ID: {v['source_id']}")
            phone = v['phone']
            if len(phone) > 20:
                notes.append(f'Phone: {phone}')
                phone = phone[:20]
            city = ', '.join(p.strip(' ,') for p in (v['city'], v['state']) if p.strip(' ,'))
            self.vendors[v['source_id']] = Vendor.objects.create(
                name=v['name'], email=v['email'], phone=phone, address=v['address'],
                city=city[:100], country=v['country'], trn=v['trn'][:20], status='active',
                notes='\n'.join(notes),
            )
        self.stdout.write(f'   Vendors: {len(self.vendors)}')

    # ---------------------------------------------------------------- employees
    def _load_employees(self):
        from apps.documents.models import Document, DocumentType
        from apps.hr.models import Employee
        from apps.hr.models_extended import UAECompliance
        from apps.settings_app.models import Company

        companies = list(Company.objects.all()[:2])
        company = companies[0] if len(companies) == 1 else None
        dl_type = DocumentType.objects.filter(name__icontains='driving').first()
        self.employees = {}
        for e in self.bundle['employees']:
            parts = e['name'].title().split()
            first, last = parts[0], ' '.join(parts[1:])
            d = lambda k: date.fromisoformat(e[k]) if e.get(k) else None  # noqa: E731
            emp = Employee.objects.create(
                first_name=first, last_name=last, email='', status='active', location='uae',
                basic_salary=money(e['salary']), date_of_joining=d('joining_date'),
                date_of_birth=d('date_of_birth'), company=company,
            )
            UAECompliance.objects.create(employee=emp, passport_expiry=d('passport_expiry'),
                                         emirates_id_expiry=d('emirates_id_expiry'))
            if e.get('driving_licence_expiry'):
                if dl_type is None:
                    dl_type = DocumentType.objects.create(name='Driving Licence', alert_days_before=30)
                Document.objects.create(document_type=dl_type, entity_type='employee',
                                        entity_name=emp.full_name, entity_id=emp.pk,
                                        expiry_date=d('driving_licence_expiry'))
            for k, label in (('passport_expiry', 'Passport'), ('emirates_id_expiry', 'Emirates ID')):
                if e.get(k) and d(k) < date.today():
                    self.warnings.append(f'{emp.full_name}: {label} already expired ({d(k)})')
            self.employees[e['name']] = emp
        self.stdout.write(f'5) Employees: {len(self.employees)} (with passport/EID expiry; '
                          f'{Document.objects.filter(entity_type="employee").count()} driving licences)')

    # ---------------------------------------------------------------- opening balances
    def _post_opening_balances(self):
        from apps.finance.models import OpeningBalanceEntry, OpeningBalanceLine
        from apps.hr.models_extended import EmployeeAdvance

        self.stdout.write('6) Opening balances (trial balance as at %s)' % self.as_of)
        obe_acct = self.acct['3060']
        ref_date = self.as_of

        def post_entry(entry_type, description, lines):
            entry = OpeningBalanceEntry.objects.create(
                entry_type=entry_type, fiscal_year=self.fy, entry_date=self.as_of,
                description=description, notes='Go-live opening balance from Tally trial balance '
                                                f'(1-Jan-{self.as_of.year} to {self.as_of:%d-%b-%Y}).',
            )
            for ln in lines:
                OpeningBalanceLine.objects.create(opening_balance_entry=entry, reference_date=ref_date, **ln)
            entry.calculate_totals()
            entry.post(self.user)
            return entry

        gl_lines, party_net = [], Decimal('0')
        n_ar = n_ap = 0
        for row in self.bundle['trial_balance']:
            dr, cr = money(row['debit']), money(row['credit'])
            account = self.acct[row['account_code']]
            kind, key = row['party_type'], row['party_key']
            if kind in ('customer', 'vendor'):
                party = (self.customers if kind == 'customer' else self.vendors)[key]
                label = party.company if kind == 'customer' else party.name
                ref = f"OB-{'AR' if kind == 'customer' else 'AP'}-{party.customer_number if kind == 'customer' else party.vendor_number}"
                line = {'account': account, 'description': f"Opening balance – {row['ledger']}",
                        'debit': dr, 'credit': cr, 'reference_number': ref,
                        kind: party}
                contra = {'account': obe_acct, 'description': f'Opening balance contra – {label}',
                          'debit': cr, 'credit': dr}
                post_entry('ar' if kind == 'customer' else 'ap', f'{label}', [line, contra])
                party_net += dr - cr
                n_ar += kind == 'customer'
                n_ap += kind == 'vendor'
                continue
            line = {'account': account, 'description': row['ledger'], 'debit': dr, 'credit': cr}
            if kind == 'bank':
                line['bank_account'] = self.banks[key]
            gl_lines.append(line)
            if kind == 'employee':
                emp = self.employees[key]
                EmployeeAdvance.objects.create(
                    employee=emp, advance_type=EmployeeAdvance.TYPE_SALARY_ADVANCE, amount=dr - cr,
                    date_issued=self.as_of, repayment_months=1, approved_by=self.user,
                    is_opening_balance=True,
                    reason=f"Opening salary advance as at {self.as_of:%d-%m-%Y} (Tally: {row['ledger']})",
                )
        # Party entries were balanced through Opening Balance Equity; reverse that net here
        if party_net:
            gl_lines.append({'account': obe_acct, 'description': 'Opening Balance Equity – customer/vendor sub-ledgers',
                             'debit': party_net if party_net > 0 else Decimal('0'),
                             'credit': -party_net if party_net < 0 else Decimal('0')})
        gl = post_entry('gl', f'Trial balance as at {self.as_of:%d-%m-%Y}', gl_lines)
        self.gl_entry = gl
        for bank in self.banks.values():  # BankAccount.current_balance is a cached copy of its GL balance
            bank.update_balance()
        self.stdout.write(f'   GL entry {gl.entry_number}: Dr {gl.total_debit:,.2f} / Cr {gl.total_credit:,.2f}; '
                          f'{n_ar} customer (AR) and {n_ap} vendor (AP) entries; '
                          f'{EmployeeAdvance.objects.count()} salary advances')

    # ---------------------------------------------------------------- stock
    def _load_stock(self):
        from apps.finance.models import TaxCode
        from apps.inventory.models import Category, Item, Stock, StockMovement, Warehouse

        wh = None
        if self.warehouse_code:
            wh = Warehouse.objects.filter(code=self.warehouse_code).first()
            if not wh:
                raise CommandError(f'Warehouse {self.warehouse_code} not found')
        wh = wh or Warehouse.objects.filter(is_active=True, status='active').order_by('pk').first()
        if not wh:
            wh = Warehouse.objects.create(name='Main Store – Umm Al Quwain', status='active')
        tax = (TaxCode.objects.filter(is_default=True, is_active=True, rate__gt=0).first()
               or TaxCode.objects.filter(is_active=True, rate=Decimal('5')).order_by('code').first())

        # merge identical description+size rows (only zero-qty duplicates exist in the sheet)
        groups: dict[tuple, list] = defaultdict(list)
        for row in self.bundle['stock']:
            key = (re.sub(r'[\s″"\']', '', row['description'].lower()),
                   re.sub(r'[\s″"\']', '', row['size'].lower()))
            groups[key].append(row)

        categories = {}
        value = Decimal('0')
        n_items = n_stock = 0
        for rows in groups.values():
            qty = sum(Decimal(r['quantity']) for r in rows)
            val = sum(Decimal(r['total_value']) for r in rows)
            main = max(rows, key=lambda r: abs(Decimal(r['quantity'])))
            price = (val / qty) if qty else Decimal(main['unit_price'])
            price = price.quantize(TWO, rounding=ROUND_HALF_UP)
            name = f"{main['description']} {main['size']}".strip()
            unit = UNIT_MAP.get(main['unit'].strip().lower(), main['unit'].strip().lower() or 'pcs')
            if qty != qty.to_integral_value() and unit in _GO_LIVE_WHOLE_UNITS:
                unit = 'length' if 'pipe' in name.lower() else 'sheet'
            text = name.lower() + ' '
            cat_name = next((c for c, keys in CATEGORY_RULES if any(k in text for k in keys)), 'General Materials')
            if cat_name not in categories:
                categories[cat_name] = (Category.objects.filter(name__iexact=cat_name).first()
                                        or Category.objects.create(name=cat_name))
            # prefer the row holding the stock, else any merged row that has a verified value
            pick = lambda k: next((r[k] for r in [main, *rows] if r[k].lower() not in NOT_VERIFIED), '')  # noqa: E731
            brand, origin = pick('brand'), pick('origin')
            desc = '; '.join(p for p in (
                f'Origin: {origin}' if origin else '',
                f"Stock sheet Sl. No {', '.join(str(r['sl_no']) for r in rows)}",
                'Availability: to verify' if any(r['availability'].lower() == 'to verify' for r in rows) else '',
            ) if p)
            item = Item.objects.create(
                name=name[:200], description=desc, category=categories[cat_name], item_type='product',
                status='active', purchase_price=price, unit=unit[:20], tax_code=tax, brand=brand[:120],
            )
            n_items += 1
            if qty:
                Stock.objects.create(item=item, warehouse=wh, quantity=qty)
                mv = StockMovement(
                    item=item, warehouse=wh, source='opening',
                    movement_type='in' if qty > 0 else 'adjustment_minus',
                    adjustment_reason='' if qty > 0 else 'correction',
                    quantity=abs(qty), unit_cost=price, movement_date=self.as_of,
                    reference=f'OPENING STOCK {self.as_of:%d-%m-%Y}',
                    notes='Opening stock from physical stock sheet; GL value posted in opening balance entry.'
                    + (' Sheet shows negative stock (issued without receipt) – verify.' if qty < 0 else ''),
                    journal_entry=self.gl_entry.journal_entry, posted=True, stock_applied=True,
                    approval_status='executed', submitted_by=self.user, approved_by=self.user,
                )
                mv.save()
                n_stock += 1
                if qty < 0:
                    self.warnings.append(f'Stock item "{name}" has negative quantity {qty} on the stock sheet')
            value += qty * price
        self.stock_value = value
        self.stdout.write(f'7) Items: {n_items} (from {len(self.bundle["stock"])} sheet rows), '
                          f'{n_stock} with stock in "{wh.name}", value AED {value:,.3f}, '
                          f'{len(categories)} categories')

    # ---------------------------------------------------------------- verification
    def _verify(self):
        from apps.finance.models import JournalEntryLine

        self.stdout.write('8) Verifying')
        expected = defaultdict(Decimal)
        for r in self.bundle['trial_balance']:
            expected[r['account_code']] += money(r['debit']) - money(r['credit'])
        actual = {
            row['account__code']: (row['d'] or 0) - (row['c'] or 0)
            for row in JournalEntryLine.objects.filter(journal_entry__status='posted')
            .values('account__code').annotate(d=Sum('debit'), c=Sum('credit'))
        }
        errors = []
        for code in sorted(set(expected) | set(actual)):
            exp, act = expected.get(code, Decimal('0')), actual.get(code, Decimal('0'))
            if exp != act:
                errors.append(f'{code}: expected {exp} got {act}')
        totals = JournalEntryLine.objects.filter(journal_entry__status='posted').aggregate(
            d=Sum('debit'), c=Sum('credit'))
        if totals['d'] != totals['c']:
            errors.append(f'GL out of balance: {totals}')
        gl_stock = actual.get('1300', Decimal('0'))
        if abs(gl_stock - self.stock_value) > Decimal('0.05'):
            errors.append(f'Stock value {self.stock_value} != inventory GL {gl_stock}')
        from apps.finance.models import Account
        for a in Account.objects.filter(code__in=list(expected)):
            sign = 1 if a.debit_increases else -1
            if a.balance != sign * expected[a.code]:
                errors.append(f'Account.balance {a.code} = {a.balance}, expected {sign * expected[a.code]}')
        if errors:
            raise CommandError('Verification failed:\n  ' + '\n  '.join(errors))
        self.stdout.write(self.style.SUCCESS(
            f'   GL matches trial balance on all {len(expected)} accounts; total Dr = Cr = '
            f'{totals["d"]:,.2f} (TB {self.tb_total:,.2f} + party contra legs); Opening Balance Equity nets to '
            f'{actual.get("3060", 0)}; inventory GL {gl_stock:,.2f} vs stock {self.stock_value:,.3f}'))

    # ---------------------------------------------------------------- after commit
    def _regenerate_item_qr(self):
        from apps.inventory.models import Item
        from apps.inventory.signals import item_regenerate_qr

        for item in Item.objects.filter(item_type='product'):
            item_regenerate_qr(Item, instance=item)
