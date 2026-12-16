"""
apps/inventory/packaging_configuration.py
=========================================
Which packaging rules a product needs, and whether it already has them all.

A product needs one ``ProductPackagingRule`` for every valid size and every
order type.  The valid sizes come from the same logic the Recipe form uses
(``apps/inventory/recipe_sizes.available_recipe_sizes``):

  * a product without size variations uses Regular only;
  * a beverage uses only the sizes it prices (Small / Medium / Large);
  * any other product with size variations keeps the supported size choices.

The order types come from ``ProductPackagingRule.ORDER_TYPE_CHOICES`` so a new
order type is never hardcoded here.

Only an active ``ProductPackagingRule`` counts.  A pending
``PackagingRuleSubmission`` is not an approved rule, so it never makes a
product "fully configured".

Nothing here reads or writes stock, and nothing here refuses a write: the
form uses these helpers for the dropdown, and ``submit_packaging_rule`` uses
them to refuse a new proposal for a product that is already complete.
"""

from .models import ProductPackagingRule
from .recipe_sizes import available_recipe_sizes


def valid_packaging_sizes(product):
    """[size value] every size this product can have a packaging rule for."""
    if product is None:
        return []
    return [value for value, _label in available_recipe_sizes(product)]


def valid_packaging_order_types():
    """[order type value] every order type a rule must cover."""
    return [value for value, _label in ProductPackagingRule.ORDER_TYPE_CHOICES]


def required_packaging_combinations(product):
    """[(size, order_type)] every combination this product needs a rule for.

    The list is empty when the product has no valid size at all (for example
    a beverage that prices no size).  Such a product can never be fully
    configured, so it stays selectable.
    """
    if product is None:
        return []
    return [
        (size, order_type)
        for size in valid_packaging_sizes(product)
        for order_type in valid_packaging_order_types()
    ]


def active_packaging_combinations(product_ids=None, exclude_rule_pk=None):
    """{product pk (str): {(size, order_type)}} covered by active rules.

    ``exclude_rule_pk`` drops one rule, so the Edit form does not count the
    rule it is editing.
    """
    rules = ProductPackagingRule.objects.all()
    if product_ids is not None:
        rules = rules.filter(product_id__in=list(product_ids))
    if exclude_rule_pk is not None:
        rules = rules.exclude(pk=exclude_rule_pk)

    covered = {}
    for product_id, size, order_type in rules.values_list(
        'product_id', 'size', 'order_type',
    ):
        covered.setdefault(str(product_id), set()).add((size, order_type))
    return covered


def missing_packaging_combinations(product, covered=None):
    """Combinations of ``product`` that no active rule covers yet."""
    if product is None:
        return []
    if covered is None:
        covered = active_packaging_combinations([product.pk]).get(
            str(product.pk), set(),
        )
    return [
        combination
        for combination in required_packaging_combinations(product)
        if combination not in covered
    ]


def is_fully_configured(product, covered=None):
    """True when an active rule covers every required combination."""
    required = required_packaging_combinations(product)
    if not required:
        return False
    if covered is None:
        covered = active_packaging_combinations([product.pk]).get(
            str(product.pk), set(),
        )
    return all(combination in covered for combination in required)


def fully_configured_products(products, exclude_rule_pk=None):
    """Set of product pks (str) whose required combinations are all covered."""
    products = [product for product in products if getattr(product, 'pk', None)]
    if not products:
        return set()
    covered = active_packaging_combinations(
        [product.pk for product in products],
        exclude_rule_pk=exclude_rule_pk,
    )
    return {
        str(product.pk)
        for product in products
        if is_fully_configured(product, covered.get(str(product.pk), set()))
    }
