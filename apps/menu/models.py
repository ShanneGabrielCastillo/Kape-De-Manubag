"""
Menu Models - Categories and Products for Kape De Manubag
"""
from decimal import Decimal

import django
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Prefetch, Q
from django.db.models.functions import Trim
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.text import slugify

# CheckConstraint used 'check=' before Django 5.1 and 'condition=' from 5.1+.
# Build the kwargs dict once so the model Meta works on any Django version.
_DJANGO_VERSION = django.VERSION[:2]
_check_constraint_kwargs = (
    {'condition': Q(stock_quantity__gte=0)}
    if _DJANGO_VERSION >= (5, 1)
    else {'check': Q(stock_quantity__gte=0)}
)


# Shared by every low-stock surface (dashboard, inventory, product
# management, POS): stock at or below this many units is "critically low".
CRITICAL_STOCK_THRESHOLD = 5


def _name_is_unchanged(instance):
    """True when this save keeps the instance's current name (compared
    case-insensitively after trimming).

    Shared by Category and Product (both normalise names the same way). It
    preserves the editing workflow for legacy duplicates: an instance that
    already shares a name with another can still be edited as long as its
    name is not changed -- only new duplicates and renames are rejected.
    """
    if not instance.pk:
        return False
    old = type(instance).objects.filter(pk=instance.pk).values_list('name', flat=True).first()
    return old is not None and old.strip().lower() == instance.name.lower()


class CategoryQuerySet(models.QuerySet):
    """Common category querysets shared by every selling surface."""

    def active(self):
        """Categories currently shown on selling surfaces (not deactivated)."""
        return self.filter(is_active=True)

    def with_sellable_products(self):
        """Active categories with their sellable products prefetched.

        One query for the categories and one for the products (via
        ``Prefetch``), so rendering every category's product grid (the
        customer menu and the POS) never triggers a query per category.
        The prefetch reuses ``Product.objects.sellable()`` so "sellable"
        means exactly the same thing on every surface.
        """
        return self.active().prefetch_related(
            Prefetch('products', queryset=Product.objects.sellable()),
        )


CategoryManager = models.Manager.from_queryset(CategoryQuerySet)


class Category(models.Model):
    """Food/drink categories"""

    # Semantic type used by the chatbot to classify categories correctly.
    # Categories carry NO packaging or packaging-fee settings: packaging
    # materials and the takeout packaging fee are configured per product
    # (ProductPackagingRule + Product.takeout_packaging_fee).
    DRINK = 'drink'
    FOOD  = 'food'
    OTHER = 'other'
    CATEGORY_TYPE_CHOICES = [
        (DRINK, 'Drink / Beverage'),
        (FOOD,  'Food / Meal'),
        (OTHER, 'Other'),
    ]

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True, blank=True)
    icon = models.CharField(max_length=10, default='🍽️')
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    category_type = models.CharField(
        max_length=10,
        choices=CATEGORY_TYPE_CHOICES,
        default=OTHER,
        help_text=(
            "Semantic type used by the AI chatbot to classify this category "
            "as a drink, food, or other. Categories have no packaging "
            "settings."
        ),
    )
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = CategoryManager()

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        # Automatic display order at the MODEL level: any creation path that
        # bypasses CategoryForm (direct ORM creates, the Django admin add
        # page — where 'order' is read-only and left at its default — seeds
        # and debug scripts) must still land on the managed 1..N sequence,
        # never on the legacy default 0.  Form-driven creates already carry
        # an assigned position (> 0) and skip this hook, so behaviour there
        # is unchanged.  Edits never enter this branch (_state.adding is
        # False), preserving the stored position.
        if self._state.adding and not self.order:
            from .services import assign_next_category_order
            assign_next_category_order(self)
        super().save(*args, **kwargs)

    # ── Name validation ─────────────────────────────────────────────────────
    # Runs for every form-driven save (create/edit views and the admin site,
    # which call full_clean()/clean()); direct ORM calls (seed data, tests)
    # use save() and are intentionally unaffected.

    def clean(self):
        """Trim the name and reject duplicates case-insensitively.

        Category names are normalized (leading/trailing whitespace removed)
        and compared case-insensitively against trimmed stored names, so
        "  drinks  " collides with "Drinks". Editing a legacy category that
        already shares a name with another category stays possible as long as
        the name itself is not changed -- only new duplicates and renames are
        rejected.
        """
        super().clean()
        if not self.name:
            return
        name = self.name.strip()
        if not name:
            raise ValidationError({'name': 'Category name cannot be empty.'})
        self.name = name
        if _name_is_unchanged(self):
            return
        if self._duplicate_name_exists():
            raise ValidationError({
                'name': (
                    f'A category named "{self.name}" already exists. '
                    'Please choose a different name.'
                ),
            })

    def _duplicate_name_exists(self):
        """True when another category uses the same name, ignoring case and
        surrounding whitespace in both the new name and the stored names
        (self is always excluded). Trim() lets whitespace-padded legacy rows
        be detected too, not just freshly typed input.
        """
        return (
            Category.objects.annotate(trimmed_name=Trim('name'))
            .filter(trimmed_name__iexact=self.name)
            .exclude(pk=self.pk)
            .exists()
        )

    def deactivate(self):
        """Soft-deactivate this category (hidden from menu/POS/dropdowns,
        products and history kept, reactivatable at any time)."""
        self.is_active = False
        self.save(update_fields=['is_active'])

    def activate(self):
        """Re-activate a deactivated category."""
        self.is_active = True
        self.save(update_fields=['is_active'])

    def delete(self, *args, **kwargs):
        # Data-integrity guard: a category that still contains products can
        # never be removed, because its products are themselves never
        # hard-deleted (Product.delete soft-deactivates and the pre_delete
        # guard blocks hard deletes). Deleting the category would cascade
        # into those products, so non-empty categories raise instead -- the
        # UI explains why and how to proceed (deactivate the category, or
        # move the products to another category first). Empty categories
        # still delete normally.
        if self.products.exists():
            raise ValidationError(CATEGORY_DELETE_ERROR)
        return super().delete(*args, **kwargs)

    def __str__(self):
        return self.name

    class Meta:
        verbose_name_plural = 'Categories'
        ordering = ['order', 'name']


def _unique_slug(name, exclude_pk=None):
    """Slugify ``name`` and append ``-N`` until it is unique across products.

    The ``-N`` suffix keeps slugs stable when two products would otherwise
    slugify identically (e.g. "Iced Coffee" and "Iced Coffee 2").
    """
    base = slugify(name)
    slug = base
    counter = 1
    while Product.objects.filter(slug=slug).exclude(pk=exclude_pk).exists():
        counter += 1
        slug = f"{base}-{counter}"
    return slug


class ProductQuerySet(models.QuerySet):
    """Common product querysets shared by every selling/reporting surface.

    Keeping the domain filters here (instead of inlining ``is_active`` /
    ``is_available`` / stock thresholds per view) means every consumer -- the
    customer menu, the POS, inventory and dashboard widgets -- uses exactly
    the same definition of "sellable" and "low stock".
    """

    def sellable(self):
        """Products that appear on the customer menu and the POS: active
        (not deactivated) AND marked available."""
        return self.filter(is_active=True, is_available=True)

    def low_stock(self):
        """Products at or below their own restock threshold."""
        return self.filter(stock_quantity__lte=F('low_stock_threshold'))


ProductManager = models.Manager.from_queryset(ProductQuerySet)


class Product(models.Model):
    """Menu items/products"""
    SIZE_CHOICES = [
        ('none', 'No Size'),
        ('small', 'Small'),
        ('medium', 'Medium'),
        ('large', 'Large'),
    ]

    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name='products')
    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=200, unique=True, blank=True)
    description = models.TextField(blank=True)
    image = models.ImageField(upload_to='products/', blank=True, null=True)

    # Pricing - supports size variants
    # ``price`` is the base/Small price. Beverages may not offer a Small size,
    # so it is nullable for them; every non-beverage product still requires a
    # price (enforced by ``clean()`` and ProductForm). ``price_medium`` /
    # ``price_large`` being blank means that beverage size is unavailable -- no
    # other size's price is substituted.
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_medium = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_large = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_hot = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    has_sizes = models.BooleanField(default=False)

    # ── Takeout packaging fee ────────────────────────────────────────────────
    # Charged once per unit on TAKE-OUT orders only; dine-in never pays it.
    # This fee is independent of the packaging MATERIALS a product consumes
    # (ProductPackagingRule / PackagingProfile): a product can use a
    # packaging profile and still charge ₱0, or charge a fee and declare
    # no packaging at all.
    takeout_packaging_fee = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text=(
            'Takeout packaging fee charged per unit of this product. '
            'Dine-in orders never pay it. Independent of packaging materials.'
        ),
    )

    is_available = models.BooleanField(default=True)
    is_active = models.BooleanField(
        default=True,
        help_text=(
            'Active products are sellable. Inactive (deactivated) products '
            'are hidden from the customer menu and the POS but are kept '
            'for historical records and can be reactivated at any time.'
        ),
    )
    deactivated_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When this product was soft-deactivated (is_active=False). '
                  'Null while the product is active.',
    )
    is_featured = models.BooleanField(default=False)
    stock_quantity = models.PositiveIntegerField(default=100)
    low_stock_threshold = models.PositiveIntegerField(default=10)

    # ── Phase 4A: Inventory tracking mode ────────────────────────────────────
    # Rev 3 §D.1. Controls which inventory ledger is used for this product.
    # 'legacy'     — existing Product.stock_quantity system (default for all
    #               existing and new products until explicitly switched).
    # 'ingredient' — new ingredient-based reservation system (Phase 5B+).
    #
    # This field is set only by the cutover service (Phase 8).  Phase 7D-2A:
    # ingredient-to-legacy rollback is RETIRED — only legacy→ingredient
    # cutovers are supported; ingredient tracking is the permanent direction
    # for active products.
    # It must NEVER be exposed on generic product forms or admin editing
    # screens. The application behavior is unchanged until Phase 5A+ reads it.
    INVENTORY_TRACKING_LEGACY     = 'legacy'
    INVENTORY_TRACKING_INGREDIENT = 'ingredient'
    INVENTORY_TRACKING_CHOICES = [
        (INVENTORY_TRACKING_LEGACY,     'Legacy'),
        (INVENTORY_TRACKING_INGREDIENT, 'Ingredient'),
    ]
    inventory_tracking_mode = models.CharField(
        max_length=10,
        choices=INVENTORY_TRACKING_CHOICES,
        # Phase 7B-1: new products are ingredient-tracked by default so
        # ordinary creation paths cannot silently reintroduce legacy
        # finished-product inventory. Existing rows keep their stored mode;
        # changes to existing products remain the cutover service's job.
        default=INVENTORY_TRACKING_INGREDIENT,
        db_index=True,
        help_text=(
            'Which inventory ledger tracks this product. '
            '"legacy" uses the existing stock_quantity system (transition '
            'only — new products are ingredient-tracked). '
            '"ingredient" uses the ingredient-based reservation system. '
            'Changed only by the inventory cutover service — never through '
            'the product edit form.'
        ),
    )

    objects = ProductManager()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(self.name, exclude_pk=self.pk)
        super().save(*args, **kwargs)

    # ── Name validation ─────────────────────────────────────────────────────
    # Runs for every form-driven save (create/edit views and the admin site,
    # which call full_clean()/clean()); direct ORM calls (seed data, stock
    # operations) use save() and are intentionally unaffected.

    def clean(self):
        """Trim the name and reject duplicates within the same category.

        Product names are normalized (leading/trailing whitespace removed)
        and compared case-insensitively, so " iced coffee  " collides with
        "Iced Coffee". The same name may still be used in different
        categories -- the menu and POS present products grouped by category.
        """
        super().clean()
        # Phase 7D-4: the Django admin change form edits ``is_active``
        # directly and never calls ``activate()``. Reusing the same
        # transition rule here turns a crafted/ticked reactivation into a
        # normal form error instead of a silent write.
        if self._would_reactivate_legacy_product():
            raise ValidationError(LEGACY_PRODUCT_REACTIVATION_ERROR)
        # Making ``price`` nullable is only for beverages that do not sell a
        # Small size. Food, meal and other products must keep a base price,
        # which the database no longer guarantees now that the column allows
        # NULL -- so validate it here for every form-driven save (including
        # the Django admin, which does not use ProductForm).
        if (self.category_id
                and self.category.category_type != Category.DRINK
                and self.price is None):
            raise ValidationError({
                'price': 'A base price is required for non-beverage products.',
            })
        if not self.name:
            return
        self.name = self.name.strip()
        if not self.name:
            return
        if _name_is_unchanged(self):
            return
        if self._duplicate_name_in_category():
            raise ValidationError({
                'name': (
                    f'A product named "{self.name}" already exists in the '
                    f'"{self.category}" category. Please choose a different name.'
                ),
            })

    def _would_reactivate_legacy_product(self):
        """True when a form save would flip an inactive legacy product back
        to active.

        Guards the Django admin change form, whose editable ``is_active``
        checkbox saves the model directly and therefore never calls
        ``activate()``. Only the transition is blocked; edits to an active
        legacy product and edits that leave it inactive are unaffected.
        """
        if (self.inventory_tracking_mode != self.INVENTORY_TRACKING_LEGACY
                or not self.is_active or not self.pk):
            return False
        return not Product.objects.filter(pk=self.pk, is_active=True).exists()

    def _duplicate_name_in_category(self):
        """True when another product in this category uses the same name,
        ignoring case (self is always excluded)."""
        if not self.category_id:
            return False
        return Product.objects.filter(
            category_id=self.category_id,
            name__iexact=self.name,
        ).exclude(pk=self.pk).exists()

    def __str__(self):
        return f"{self.name} - ₱{self.price}"

    @property
    def is_low_stock(self):
        """True when stock is at or below this product's own threshold.

        The per-instance counterpart of ``Product.objects.low_stock()``
        (used e.g. by the realtime stock alerts).
        """
        return self.stock_quantity <= self.low_stock_threshold

    @property
    def is_critical_stock(self):
        """True when stock is at or below the shared critical threshold."""
        return self.stock_quantity <= CRITICAL_STOCK_THRESHOLD

    @property
    def stock_status(self):
        """'critical', 'low' or 'ok' for stock-level displays.

        One definition shared by the dashboard, inventory, product
        management and POS templates so every surface agrees on what counts
        as critically low (<= CRITICAL_STOCK_THRESHOLD) vs low (<= this
        product's own low_stock_threshold) vs OK.
        """
        if self.is_critical_stock:
            return 'critical'
        if self.is_low_stock:
            return 'low'
        return 'ok'

    @property
    def listing_price(self):
        """``(size_label, price)`` shown in the Product Management listing.

        Food/meal products keep their base price with no size label, exactly
        as before. A beverage's base price is its Small size, which may be
        blank while Medium/Large are priced, so the listing falls back in
        Small -> Medium -> Large order instead of showing an empty price.
        ``(None, None)`` means no price is configured at all.

        Only the staff listing uses this fallback; menu/POS pricing and
        ``get_price_for_size()`` are unchanged. Select the related category
        (``select_related('category')``) when iterating many products.
        """
        if (self.category_id
                and self.category.category_type == Category.DRINK):
            if self.price is not None:
                return None, self.price          # Small is the standard price
            if self.price_medium is not None:
                return 'Medium', self.price_medium
            if self.price_large is not None:
                return 'Large', self.price_large
            return None, None
        return None, self.price

    @property
    def listing_price_display(self):
        """Human-readable listing price, never ``₱None``.

        Only the price is shown ("₱55.00"); the size a fallback price came
        from is not printed.  The price selection rules are unchanged.
        """
        _label, price = self.listing_price
        if price is None:
            return 'No price set'
        return f'₱{price}'

    def get_price_for_size(self, size='none'):
        prices = {
            'none': self.price,
            'small': self.price,
            'medium': self.price_medium or self.price,
            'large': self.price_large or self.price,
            'hot': self.price_hot or self.price,
        }
        return prices.get(size, self.price)

    def reduce_stock(self, quantity):
        """Atomically reduce stock. Raises ValueError if insufficient.

        The decrement is a single conditional UPDATE (``stock_quantity >=
        quantity``), so the availability check and the subtraction happen in
        one atomic statement: two simultaneous orders can never both pass a
        stale pre-check and drive stock below zero -- the second one's UPDATE
        simply affects no row and raises instead. The ``updated_at`` pin
        keeps the row's timestamp unchanged, exactly like the previous
        ``save(update_fields=['stock_quantity'])``. ``QuerySet.update()``
        bypasses ``save()``, so the post_save signal (realtime low-stock
        alert) is replayed manually to preserve the old behaviour.
        """
        updated = Product.objects.filter(
            pk=self.pk,
            stock_quantity__gte=quantity,
        ).update(
            stock_quantity=F('stock_quantity') - quantity,
            # QuerySet.update() bumps auto_now fields; pin it to itself so
            # deductions behave exactly like the previous save() call.
            updated_at=F('updated_at'),
        )
        if not updated:
            # Re-read the real value: under a concurrent order the instance
            # may hold a stale snapshot, but the message should always show
            # what is actually available.
            available = Product.objects.filter(pk=self.pk).values_list(
                'stock_quantity', flat=True,
            ).first()
            raise ValueError(
                f"Insufficient stock for '{self.name}'. "
                f"Available: {available}, Requested: {quantity}"
            )
        self.refresh_from_db(fields=['stock_quantity'])
        post_save.send(sender=Product, instance=self, created=False)

    def restore_stock(self, quantity):
        """Atomically restore stock."""
        self.stock_quantity = F('stock_quantity') + quantity
        self.save(update_fields=['stock_quantity'])
        self.refresh_from_db(fields=['stock_quantity'])

    # ── Soft-deactivation workflow ──────────────────────────────────────────
    # Products are deactivated, never deleted, so every historical reference
    # (order items, reports, finance records, analytics) keeps its link to
    # this product and its ID survives untouched.

    def deactivate(self):
        """Soft-deactivate this product (hidden from menu/POS, history kept)."""
        self.is_active = False
        self.deactivated_at = timezone.now()
        self.save(update_fields=['is_active', 'deactivated_at', 'updated_at'])

    def activate(self):
        """Re-activate a deactivated product.

        Phase 7D-4: legacy-tracked products are historical. They may be
        deactivated and edited, but not brought back into service; only an
        explicit, audited conversion may make them sellable again. The check
        runs before any field is mutated, so a rejected call cannot leave
        partial state or touch ``deactivated_at``.
        """
        if (self.inventory_tracking_mode == self.INVENTORY_TRACKING_LEGACY
                and not self.is_active):
            raise ValidationError(LEGACY_PRODUCT_REACTIVATION_ERROR)
        self.is_active = True
        self.deactivated_at = None
        self.save(update_fields=['is_active', 'deactivated_at', 'updated_at'])

    def delete(self, *args, **kwargs):
        # Permanent deletion is disabled: products are soft-deactivated instead
        # (is_active=False, deactivated_at set), so order items, inventory
        # logs and cart rows never dangle and the product ID is preserved.
        # Bulk ``QuerySet.delete()`` is blocked by the ``pre_delete`` signal.
        self.deactivate()
        return 0, {}  # nothing was removed from the database

    class Meta:
        ordering = ['category', 'name']
        indexes = [
            # Covers Product.objects.sellable() — filter(is_active=True, is_available=True)
            # which runs on nearly every page (menu, POS, dashboard low-stock, inventory).
            models.Index(
                fields=['is_active', 'is_available'],
                name='idx_product_sellable',
            ),
        ]
        constraints = [
            # Hard database-level guarantee: stock can never be negative,
            # even if a future code path forgets to check before writing.
            # _check_constraint_kwargs handles the Django < 5.1 / >= 5.1
            # API difference (check= vs condition=).
            models.CheckConstraint(
                **_check_constraint_kwargs,
                name='product_stock_non_negative',
            ),
            # Phase 4A: inventory tracking mode must be one of two defined values.
            # The field is set only by the cutover service (Phase 8; rollback to
            # legacy retired in Phase 7D-2A);
            # all records default to 'legacy' and this constraint is the DB-level
            # backstop against invalid writes.
            models.CheckConstraint(
                **({'condition': Q(inventory_tracking_mode__in=['legacy', 'ingredient'])}
                   if _DJANGO_VERSION >= (5, 1) else
                   {'check': Q(inventory_tracking_mode__in=['legacy', 'ingredient'])}),
                name='product_inventory_mode_valid',
            ),
        ]



PRODUCT_SOFT_DELETE_ERROR = (
    'Products cannot be deleted from the database. Deactivate them instead; '
    'their order and report history stays intact.'
)

# Phase 7D-4: shared by ``Product.activate()`` (direct callers) and
# ``Product.clean()`` (the Django admin change form, which saves the model
# without going through ``activate()``).
LEGACY_PRODUCT_REACTIVATION_ERROR = (
    'This product uses legacy inventory tracking and cannot be reactivated. '
    'Convert it to ingredient tracking (configure its recipes and packaging, '
    'then run the cutover) or leave it deactivated. Historical orders, '
    'inventory logs and reports are not affected.'
)

CATEGORY_DELETE_ERROR = (
    'Categories that still contain products cannot be deleted. Move the '
    'products to another category first -- a category can only be deleted '
    'once it is empty.'
)


@receiver(pre_delete, sender=Category)
def _block_category_delete_with_products(sender, instance, **kwargs):
    """Block *any* delete of a category that still contains products,
    including bulk ``QuerySet.delete()`` (which bypasses
    ``Category.delete()``) and cascades from related models.

    Deleting a non-empty category would cascade into products that are
    themselves never hard-deleted, so every code path -- the view, the admin
    site and direct ORM calls -- must refuse the same way. Empty categories
    pass through untouched.
    """
    if instance.products.exists():
        raise ValidationError(CATEGORY_DELETE_ERROR)


@receiver(pre_delete, sender=Product)
def _block_product_hard_delete(sender, instance, **kwargs):
    """Block *any* hard delete of a product, including bulk
    ``QuerySet.delete()`` (which bypasses ``Product.delete()``) and the
    cascade from deleting a Category. Soft deactivation -- via
    ``deactivate()`` or ``Product.delete()`` -- is the only way to remove a
    product from sale, preserving every historical reference and the product
    ID. Modeled after the CustomUser guard in apps/accounts.

    CAUTION: raising inside ``transaction.atomic()`` marks the connection for
    rollback; callers that catch the exception and keep querying must do so
    inside a savepoint (see the category_delete view, which checks for
    products BEFORE deleting instead of relying on this exception).
    """
    raise ValidationError(PRODUCT_SOFT_DELETE_ERROR)
