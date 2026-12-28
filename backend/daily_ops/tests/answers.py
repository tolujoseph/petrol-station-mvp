"""Give a draft the answers a manager would, where a test is about something else."""

SALES = ('gross_cash_sales', 'pos_sales', 'sales_transfer', 'credit_sales')
REQUIRED = {'operational': ('deliveries',), 'financial': ('pos_sales', 'sales_transfer', 'credit_sales', 'expense')}


def answer(client, rev):
    """Confirm absent categories as none and say Not sure for blank fuels and payment methods."""
    recorded = {row['classification'] for row in rev['financial_facts'] if row['financial_effect'] == 'included'}
    if rev['deliveries']: recorded.add('deliveries')
    body = {'expected_version': rev['version'],
            'confirmed_none': sorted((set(rev['confirmed_none']) | set(REQUIRED[rev['stage']])) - recorded)}
    if rev['financial_facts']:
        body['financial_facts'] = [
            {'id': row['id'], 'amount': row['amount'],
             **({'product_unknown': True} if row['classification'] in SALES and not row['product_type'] else {}),
             **({'payment_method': 'unknown'} if row['classification'] == 'expense' and not row['payment_method'] else {})}
            for row in rev['financial_facts']]
    response = client.patch(f'/api/stage-revisions/{rev["id"]}/', body, format='json')
    assert response.status_code == 200, response.data
    return response.data
