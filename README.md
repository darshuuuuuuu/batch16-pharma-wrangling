# Batch 16 - Python Task 3: Pharma Sales Wrangling

Combines ERP orders, field sales adjustments and drug pricing into three PostgreSQL tables.

## Run
    pip install -r requirements.txt
    copy config\settings.example.ini config\settings.ini
    python src/wrangle_pharma_sales.py

## Verified results
| Table | Rows |
|---|---|
| wrangled_specialty_sales | 4 |
| quarantine_rejected_orders | 3 |
| territory_performance_summary | 3 |

Quarantined: ORD-3004 (unknown drug), ORD-3006 (negative quantity), ORD-3008 (missing HCP ID).
Cancelled and excluded: ORD-3007.
Territory net revenue: NORTH 2760.00, SOUTH 13140.00, WEST 11205.00.

Note: order dates are parsed with explicit formats (YYYY-MM-DD, DD/MM/YYYY)
because mixed parsing with dayfirst=True swapped day and month for ISO dates.
