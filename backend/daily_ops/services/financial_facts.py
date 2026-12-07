"""Shared definition of facts that contribute to financial outcomes."""


def effective_facts(facts):
    return [fact for fact in facts if fact.financial_effect == 'included']
