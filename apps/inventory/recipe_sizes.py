"""
apps/inventory/recipe_sizes.py
==============================
Which Recipe sizes a product offers, and why.

The Recipe form used to offer every size in ``Recipe.SIZE_CHOICES`` (Regular,
Small, Medium, Large, Hot) for every product. For a beverage that is wrong:
the customer menu sells a drink only at the sizes that product prices, and a
drink has no "Regular" size at all.

Beverage rule (``Category.category_type == 'drink'``):

  * the only possible sizes are Small, Medium and Large;
  * Regular and Hot are never offered;
  * a size is offered only when the product assigns its own price to it:
      Small  -> ``Product.price``         (the base price; the same field
                                            ``get_price_for_size('small')``
                                            and the menu's "Regular — ₱"
                                            option already use)
      Medium -> ``Product.price_medium``
      Large  -> ``Product.price_large``
  * a blank Medium/Large price means "this size is unavailable". It is never
    filled in from the base price: the menu does not sell that size, so its
    recipe must not be configurable either.
  * Medium/Large are also unavailable while the product has size variations
    turned off (``has_sizes`` is False), because the menu hides them then.

Food/meal products keep their previous behaviour unchanged: an unsized
product always uses Regular, and a sized product keeps offering the full
``Recipe.SIZE_CHOICES`` list.

Nothing here reads or writes stock; it is pure configuration logic shared by
the Recipe form, the Recipe views and ``create_recipe_revision``.
"""

from .models import Recipe


# Beverage sizes, in the order they are offered. Labels match the menu.
BEVERAGE_SIZE_CHOICES = [
    (Recipe.SIZE_SMALL,  'Small'),
    (Recipe.SIZE_MEDIUM, 'Medium'),
    (Recipe.SIZE_LARGE,  'Large'),
]

BEVERAGE_REGULAR_ERROR = (
    'Beverages do not use a Regular recipe size. Choose Small, Medium or '
    'Large instead.'
)

BEVERAGE_SIZE_UNAVAILABLE_ERROR = (
    'The selected size is not available for this beverage. A beverage size '
    'can be used only when this product sets its own price for it: Small '
    'uses the base price, Medium uses the Medium price and Large uses the '
    'Large price. A blank price means the size is not sold.'
)


def is_beverage_product(product):
    """True when the product belongs to a Drink / Beverage category.

    Category.type is the app's own semantic flag (``Category.DRINK``), not a
    name match, so renaming a category cannot change this rule.
    """
    category = getattr(product, 'category', None)
    if category is None:
        return False
    return category.category_type == 'drink'


def _beverage_price(product, size):
    """The product's own price for one beverage size, or None when unset."""
    if size == Recipe.SIZE_SMALL:
        return product.price
    if size == Recipe.SIZE_MEDIUM:
        return product.price_medium
    if size == Recipe.SIZE_LARGE:
        return product.price_large
    return None


def available_recipe_sizes(product):
    """[(size value, label)] the Recipe form may offer for this product.

    Beverages: only the priced Small/Medium/Large sizes (never Regular/Hot).
    Food and other products: exactly the previous behaviour.
    """
    if product is None:
        return []

    if is_beverage_product(product):
        sizes = []
        for value, label in BEVERAGE_SIZE_CHOICES:
            if value != Recipe.SIZE_SMALL and not product.has_sizes:
                # Size variations are switched off on this product, so the
                # menu does not sell (or price) Medium/Large.
                continue
            if _beverage_price(product, value) is not None:
                sizes.append((value, label))
        return sizes

    if not product.has_sizes:
        return [(Recipe.SIZE_NONE, 'Regular')]
    return list(Recipe.SIZE_CHOICES)


def recipe_size_error(product, size):
    """Return a user-facing error for an invalid beverage size, else None.

    Only beverages are constrained here; food/meal products return None so
    their existing rules (``RecipeForm``) stay exactly as they were.

    Rejected for a beverage:
      * Regular / Hot (not a beverage size);
      * a size whose own price is blank;
      * a size that is disabled on the product (size variations off);
      * any size the selected product does not offer.
    """
    if product is None or not is_beverage_product(product):
        return None
    if size == Recipe.SIZE_NONE:
        return BEVERAGE_REGULAR_ERROR
    if size not in [value for value, _label in available_recipe_sizes(product)]:
        return BEVERAGE_SIZE_UNAVAILABLE_ERROR
    return None
