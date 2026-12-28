"""Give a draft the answers a manager would, where a test is about something else."""

SALES = ('gross_cash_sales', 'pos_sales', 'sales_transfer', 'credit_sales')
REQUIRED = {'operational': ('deliveries',), 'financial': ('pos_sales', 'sales_transfer', 'credit_sales', 'expense')}


def fact_answers(row):
    answers, named = {}, row['field_version_id'] or row['recipient']
    if row['classification'] in SALES and not row['product_type']: answers['product_unknown'] = True
    if row['classification'] == 'credit_sales' and not named: answers['recipient'] = 'Test customer'
    if row['classification'] == 'expense':
        if not row['payment_method']: answers['payment_method'] = 'unknown'
        if not named and not row['description']: answers['description'] = 'Test expense'
    return answers


def answer(client, rev):
    """Confirm absent categories as none and fill in blank fuels, payment methods, customers and reasons."""
    recorded = {row['classification'] for row in rev['financial_facts'] if row['financial_effect'] == 'included'}
    if rev['deliveries']: recorded.add('deliveries')
    body = {'expected_version': rev['version'],
            'confirmed_none': sorted((set(rev['confirmed_none']) | set(REQUIRED[rev['stage']])) - recorded)}
    if rev['financial_facts']:
        body['financial_facts'] = [{'id': row['id'], 'amount': row['amount'], **fact_answers(row)} for row in rev['financial_facts']]
    if rev['movements']:
        body['movements'] = [{'tank': row['tank_id'], **{key: row[key] for key in ('kind', 'quantity', 'through_nozzle')},
                              'description': row['description'] or 'Test reason'} for row in rev['movements']]
    response = client.patch(f'/api/stage-revisions/{rev["id"]}/', body, format='json')
    assert response.status_code == 200, response.data
    return response.data
