"""
Inventory Forms
"""
from decimal import Decimal

from django import forms
from .models import (
    Category,
    Warehouse,
    StorageLocation,
    Item,
    ItemGroup,
    Stock,
    StockMovement,
    ConsumableRequest,
    ConsumableRequestItem,
    ConditionLog,
)


def _resolve_hidden_is_active(form):
    if 'is_active' in form.data:
        return True
    if form.instance.pk:
        return form.instance.is_active
    return True


class LocaleDecimalField(forms.DecimalField):
    """DecimalField that accepts comma as decimal separator (e.g. 10,50)."""
    def to_python(self, value):
        if value is None or value == '':
            return None
        if isinstance(value, (int, float)):
            return value
        s = str(value).strip().replace(',', '.')
        if not s:
            return None
        return super().to_python(s)


class TaxCodeSelect(forms.Select):
    """Tax code dropdown with data-rate on each option for VAT preview."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        pk = getattr(value, 'value', value)
        if pk not in ('', None):
            from apps.finance.models import TaxCode
            try:
                tc = TaxCode.objects.get(pk=pk)
                option.setdefault('attrs', {})
                option['attrs']['data-rate'] = str(tc.rate)
            except (TaxCode.DoesNotExist, TypeError, ValueError):
                pass
        return option


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ['is_active', 'name', 'code', 'parent', 'description']
        widgets = {
            'description': forms.Textarea(attrs={'rows': 2}),
            'code': forms.TextInput(attrs={'placeholder': 'Auto-generated if left blank'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True
        for field_name, field in self.fields.items():
            if field_name == 'parent':
                field.widget.attrs['class'] = 'form-select'
            elif field_name != 'is_active':
                field.widget.attrs['class'] = 'form-control'
        parent_qs = Category.objects.filter(is_active=True).order_by('name')
        if self.instance.pk:
            parent_qs = parent_qs.exclude(pk=self.instance.pk)
        self.fields['parent'].queryset = parent_qs
        self.fields['parent'].required = False
        self.fields['parent'].empty_label = 'None (root category)'
        self.fields['code'].required = False
        self.fields['description'].required = False

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        return cleaned


class WarehouseForm(forms.ModelForm):
    class Meta:
        model = Warehouse
        fields = ['is_active', 'name', 'code', 'address', 'contact_person', 'phone', 'status']
        widgets = {
            'address': forms.Textarea(attrs={'rows': 2}),
            'code': forms.TextInput(attrs={'placeholder': 'Auto-generated if left blank'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True
        for field_name, field in self.fields.items():
            if field_name == 'status':
                field.widget.attrs['class'] = 'form-select'
            elif field_name != 'is_active':
                field.widget.attrs['class'] = 'form-control'
        self.fields['code'].required = False
        self.fields['address'].required = False
        self.fields['contact_person'].required = False
        self.fields['phone'].required = False

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        return cleaned


class ItemForm(forms.ModelForm):
    """
    Form for Inventory Items.
    Tax Code determines VAT rate - No Tax Code = 0% VAT (Out of Scope)
    """
    purchase_price = LocaleDecimalField(max_digits=15, decimal_places=2, required=False, min_value=0)
    selling_price = LocaleDecimalField(max_digits=15, decimal_places=2, required=False, min_value=0)
    minimum_selling_price = LocaleDecimalField(max_digits=15, decimal_places=2, required=False, min_value=0)
    maximum_selling_price = LocaleDecimalField(max_digits=15, decimal_places=2, required=False, min_value=0)
    
    class Meta:
        model = Item
        fields = [
            'is_active', 'name', 'description', 'category', 'item_groups', 'item_type', 'status',
            'purchase_price', 'selling_price',
            'minimum_selling_price', 'minimum_selling_price_type',
            'maximum_selling_price', 'maximum_selling_price_type',
            'unit', 'minimum_stock', 'tax_code',
            'condition_status', 'condition_notes', 'track_by_serial',
            'storage_location_master', 'storage_location', 'barcode',
            'brand', 'serial_batch_number', 'purchase_date', 'warranty_expiry',
            'product', 'size',
        ]
        widgets = {
            'item_groups': forms.SelectMultiple(
                attrs={
                    'class': 'form-select item-groups-multiselect',
                    'data-placeholder': 'Search and select groups…',
                },
            ),
            'description': forms.Textarea(attrs={'rows': 2}),
            'purchase_price': forms.NumberInput(attrs={'step': 'any', 'min': '0', 'placeholder': '0.00'}),
            'selling_price': forms.NumberInput(attrs={'step': 'any', 'min': '0', 'placeholder': '0.00'}),
            'minimum_selling_price': forms.NumberInput(attrs={'step': 'any', 'min': '0', 'placeholder': '0.00', 'class': 'form-control selling-bound-value'}),
            'maximum_selling_price': forms.NumberInput(attrs={'step': 'any', 'min': '0', 'placeholder': '0.00', 'class': 'form-control selling-bound-value'}),
            'minimum_selling_price_type': forms.RadioSelect(
                attrs={'class': 'selling-bound-type'},
            ),
            'maximum_selling_price_type': forms.RadioSelect(
                attrs={'class': 'selling-bound-type'},
            ),
            'minimum_stock': forms.NumberInput(attrs={'step': 'any', 'min': '0', 'placeholder': '0.00'}),
            'tax_code': TaxCodeSelect(attrs={'class': 'form-select', 'id': 'id_tax_code'}),
            'barcode': forms.TextInput(attrs={'id': 'id_barcode', 'autocomplete': 'off'}),
            'purchase_date': forms.DateInput(attrs={'type': 'date'}),
            'warranty_expiry': forms.DateInput(attrs={'type': 'date'}),
            'track_by_serial': forms.CheckboxInput(attrs={'class': 'form-check-input', 'role': 'switch'}),
        }
    
    def __init__(self, *args, **kwargs):
        from apps.finance.models import TaxCode
        self._user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True
        for field_name, field in self.fields.items():
            if field_name in ['category', 'item_type', 'status', 'tax_code', 'condition_status', 'storage_location_master', 'item_groups', 'product']:
                if field_name == 'item_groups':
                    # Select2 multi-select — initialized in item_form.html extra_js (not generic .select2)
                    field.widget.attrs['class'] = 'form-select item-groups-multiselect'
                elif field_name == 'tax_code':
                    field.widget.attrs.setdefault('class', 'form-select')
                    field.widget.attrs['id'] = 'id_tax_code'
                else:
                    field.widget.attrs['class'] = 'form-select'
            elif field_name in ('minimum_selling_price_type', 'maximum_selling_price_type'):
                continue
            elif field_name in ('minimum_selling_price', 'maximum_selling_price'):
                field.widget.attrs.setdefault('class', 'form-control selling-bound-value')
            elif field_name == 'condition_notes':
                field.widget = forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'e.g., Assigned to John, Bay 3 / Sent for repair on...'})
            elif field_name in ('purchase_date', 'warranty_expiry'):
                field.widget.attrs['class'] = 'form-control'
            elif field_name in ('track_by_serial', 'is_active'):
                field.widget.attrs['class'] = 'form-check-input'
                if field_name == 'track_by_serial':
                    field.widget.attrs['role'] = 'switch'
            else:
                field.widget.attrs['class'] = 'form-control'
        self.fields['category'].queryset = Category.objects.filter(is_active=True).order_by('name')
        self.fields['item_groups'].queryset = ItemGroup.objects.all().order_by('name')
        self.fields['item_groups'].required = False
        from .models import Product
        self.fields['product'].queryset = Product.objects.filter(is_active=True).order_by('name')
        self.fields['product'].required = False
        self.fields['product'].empty_label = '— None (stand-alone item) —'
        self.fields['size'].required = False
        self.fields['size'].widget.attrs.setdefault('placeholder', 'e.g. 90 cm, 1/2"')
        self.fields['storage_location_master'].queryset = StorageLocation.objects.filter(is_active=True)
        self.fields['storage_location_master'].required = False
        self.fields['storage_location_master'].label = 'Storage location master'
        self.fields['storage_location_master'].empty_label = '— Select preset —'
        self.fields['storage_location'].required = False
        self.fields['storage_location'].label = 'Storage location'
        self.fields['storage_location'].widget = forms.TextInput(
            attrs={'class': 'form-control', 'placeholder': 'Shelf, rack, or free-text location'}
        )
        self.fields['barcode'].required = False
        # Brand is mandatory only for products; services may leave it blank.
        # Enforced conditionally in clean() based on item_type.
        self.fields['brand'].required = False
        self.fields['serial_batch_number'].required = False
        self.fields['purchase_date'].required = False
        self.fields['warranty_expiry'].required = False
        
        # Tax Code queryset and default
        self.fields['tax_code'].queryset = TaxCode.objects.filter(is_active=True)
        self.fields['tax_code'].required = False
        self.fields['tax_code'].empty_label = "-- No Tax (Out of Scope) --"
        
        # Optional fields with model defaults
        self.fields['minimum_stock'].required = False
        self.fields['minimum_selling_price'].required = False
        self.fields['maximum_selling_price'].required = False
        self.fields['minimum_selling_price_type'].required = False
        self.fields['maximum_selling_price_type'].required = False
        self.fields['minimum_selling_price_type'].label = ''
        self.fields['maximum_selling_price_type'].label = ''
        self.fields['minimum_selling_price'].label = ''
        self.fields['maximum_selling_price'].label = ''
        self.fields['condition_status'].required = False
        self.fields['description'].required = False
        self.fields['condition_notes'].required = False
        
        # Pre-select default tax code if creating new item
        if not self.instance.pk:
            default_tax_code = TaxCode.objects.filter(is_active=True, is_default=True).first()
            if default_tax_code:
                self.fields['tax_code'].initial = default_tax_code
            if 'status' in self.fields:
                del self.fields['status']
    
    def clean_name(self):
        name = (self.cleaned_data.get('name') or '').strip()
        if not name:
            return name
        dup = Item.objects.filter(name__iexact=name, is_active=True)
        if self.instance.pk:
            dup = dup.exclude(pk=self.instance.pk)
        if dup.exists():
            raise forms.ValidationError('An item with this name already exists.')
        return name

    def clean_barcode(self):
        barcode = (self.cleaned_data.get('barcode') or '').strip()
        if not barcode:
            return ''
        dup = Item.objects.filter(barcode__iexact=barcode, is_active=True)
        if self.instance.pk:
            dup = dup.exclude(pk=self.instance.pk)
        if dup.exists():
            raise forms.ValidationError('An item with this barcode already exists.')
        return barcode

    def clean_brand(self):
        # Requirement depends on item_type, so enforce in clean(); here just normalise.
        return (self.cleaned_data.get('brand') or '').strip()

    def clean_purchase_price(self):
        val = self.cleaned_data.get('purchase_price')
        from decimal import Decimal
        return val if val is not None else Decimal('0.00')
    
    def clean_selling_price(self):
        val = self.cleaned_data.get('selling_price')
        from decimal import Decimal
        return val if val is not None else Decimal('0.00')

    def clean_minimum_selling_price(self):
        val = self.cleaned_data.get('minimum_selling_price')
        from decimal import Decimal
        return val if val is not None else Decimal('0.00')

    def clean_maximum_selling_price(self):
        val = self.cleaned_data.get('maximum_selling_price')
        from decimal import Decimal
        return val if val is not None else Decimal('0.00')
    
    def clean_minimum_stock(self):
        val = self.cleaned_data.get('minimum_stock')
        from decimal import Decimal
        return val if val is not None else Decimal('0.00')
    
    def clean_condition_status(self):
        val = self.cleaned_data.get('condition_status')
        return val if val else 'in_store'

    def clean(self):
        from decimal import Decimal
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        track = cleaned.get('track_by_serial')
        item_type = cleaned.get('item_type')
        if track and item_type == 'service':
            self.add_error('track_by_serial', 'Services cannot be tracked by model number.')
        # Brand is mandatory for products, optional for services.
        if item_type == 'product' and not (cleaned.get('brand') or '').strip():
            self.add_error('brand', 'Brand is required for products.')
        # Purchase price is mandatory for products, optional for services.
        if item_type == 'product':
            pp = cleaned.get('purchase_price')
            if pp is None or pp <= 0:
                self.add_error('purchase_price', 'Purchase price is required for products.')
        instance = self.instance
        if instance.pk:
            from .models import ItemSerialNumber
            if not track and instance.track_by_serial and instance.serial_numbers.filter(is_active=True).exists():
                self.add_error(
                    'track_by_serial',
                    'Cannot disable while model numbers are registered for this item.',
                )

        min_sp = Item.resolve_selling_price_bound(
            cleaned.get('minimum_selling_price'),
            cleaned.get('minimum_selling_price_type') or Item.SELLING_PRICE_BOUND_AMOUNT,
            cleaned.get('selling_price'),
        )
        max_sp = Item.resolve_selling_price_bound(
            cleaned.get('maximum_selling_price'),
            cleaned.get('maximum_selling_price_type') or Item.SELLING_PRICE_BOUND_AMOUNT,
            cleaned.get('selling_price'),
        )
        if min_sp > 0 and max_sp > 0 and min_sp > max_sp:
            self.add_error('maximum_selling_price', 'Maximum must be greater than or equal to minimum.')
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        if instance.storage_location_master_id:
            instance.storage_location = ''
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class StockAdjustmentForm(forms.Form):
    """Form for stock adjustments."""
    item = forms.ModelChoiceField(
        queryset=Item.objects.none(),  # Set in __init__ to avoid queryset caching
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_item'}),
        required=True,
        empty_label="Select an item..."
    )
    warehouse = forms.ModelChoiceField(
        queryset=Warehouse.objects.none(),  # Set in __init__ to avoid queryset caching
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_warehouse'}),
        required=True,
        empty_label="Select a warehouse..."
    )
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Set querysets fresh each time form is instantiated
        # Show all active items - user can adjust stock for any item
        self.fields['item'].queryset = Item.usable().order_by('name')
        self.fields['warehouse'].queryset = Warehouse.objects.filter(is_active=True, status='active').order_by('name')
    quantity = forms.DecimalField(
        max_digits=15,
        decimal_places=2,
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'})
    )
    movement_type = forms.ChoiceField(
        choices=[('in', 'Stock In'), ('out', 'Stock Out'), ('adjustment_plus', 'Adjustment (+)'), ('adjustment_minus', 'Adjustment (-)')],
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_movement_type'})
    )
    adjustment_reason = forms.ChoiceField(
        choices=[('', '-- Select reason --')] + list(StockMovement.ADJUSTMENT_REASON_CHOICES),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_adjustment_reason'}),
    )
    reference = forms.CharField(
        max_length=200,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control'})
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2})
    )

    def clean(self):
        cleaned = super().clean()
        from apps.inventory.quantity import check_whole_quantity

        check_whole_quantity(self, cleaned, item_field='item')
        item = cleaned.get('item')
        if item and item.track_by_serial:
            raise ValidationError(
                'This item is tracked by model number. Receive stock via Purchase Order '
                'and deliver to projects from the project page.'
            )
        mt = cleaned.get('movement_type', '')
        reason = cleaned.get('adjustment_reason', '')
        if mt in ('adjustment_plus', 'adjustment_minus') and not reason:
            self.add_error('adjustment_reason', 'Adjustment reason is required for inventory adjustments.')
        return cleaned


# ============ CONSUMABLE REQUEST FORMS ============

class ConsumableRequestForm(forms.ModelForm):
    """
    Form for creating consumable requests (full page, multi-item).
    """
    class Meta:
        model = ConsumableRequest
        fields = ['is_active', 'department', 'project', 'priority', 'required_by_date', 'remarks']
        widgets = {
            'department': forms.Select(attrs={'class': 'form-select'}),
            'project': forms.Select(attrs={'class': 'form-select consumable-project-select'}),
            'priority': forms.Select(attrs={'class': 'form-select'}),
            'required_by_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'remarks': forms.Textarea(attrs={'rows': 3, 'class': 'form-control', 'placeholder': 'Optional remarks'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.hr.models import Department
        from apps.projects.models import Project

        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True
        self.fields['remarks'].label = 'Remarks'
        self.fields['department'].queryset = Department.objects.filter(is_active=True)
        self.fields['department'].required = False
        project_qs = Project.objects.filter(is_active=True).exclude(
            status__in=['draft', 'cancelled']
        )
        if self.is_bound:
            self.fields['project'].queryset = project_qs.order_by('-created_at', 'name')
        elif self.instance.pk and self.instance.project_id:
            self.fields['project'].queryset = project_qs.filter(pk=self.instance.project_id)
        else:
            initial_project = self.initial.get('project')
            if initial_project is not None and hasattr(initial_project, 'pk'):
                initial_project = initial_project.pk
            if initial_project:
                self.fields['project'].queryset = project_qs.filter(pk=initial_project)
            else:
                self.fields['project'].queryset = Project.objects.none()
        self.fields['project'].required = False
        self.fields['project'].empty_label = '— Select project (optional) —'
        self.fields['required_by_date'].required = False
        self.fields['remarks'].required = False

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        return cleaned


class ConsumableRequestItemForm(forms.ModelForm):
    class Meta:
        model = ConsumableRequestItem
        fields = ['item', 'quantity']
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        product_qs = Item.usable().filter(item_type='product').order_by('item_code', 'name')
        if self.is_bound:
            self.fields['item'].queryset = product_qs
        elif self.instance.pk and self.instance.item_id:
            self.fields['item'].queryset = product_qs.filter(pk=self.instance.item_id)
        else:
            self.fields['item'].queryset = product_qs.none()
        self.fields['item'].widget.attrs['class'] = 'form-select consumable-item-select'
        # Blank rows (e.g. the trailing auto-added row, or a half-filled row with
        # no item picked) are ignored on save rather than raising "item required",
        # so they never silently block the whole form.
        self.fields['item'].required = False
        # Quantity is validated in clean() only for rows that have an item. This
        # keeps a removed/placeholder row (whose fields may be absent from POST
        # while the management form still counts it) from firing a spurious
        # "quantity required" error and blocking the whole save.
        self.fields['quantity'].required = False
        self.fields['quantity'].widget.attrs.update({
            'class': 'form-control',
            'step': '0.01',
            'min': '0.01',
            'inputmode': 'decimal',
        })
        if not self.instance.pk:
            self.fields['quantity'].initial = Decimal('1')

    def clean(self):
        cleaned = super().clean()
        item = cleaned.get('item')
        # A row with no item is a placeholder — skip quantity validation; the
        # formset drops it on save instead of erroring.
        if not item:
            return cleaned
        qty = cleaned.get('quantity')
        if qty in (None, ''):
            self.add_error('quantity', 'This field is required.')
            return cleaned
        normalized = Item.normalize_quantity(item, qty)
        if item.requires_whole_quantity() and qty != qty.to_integral_value():
            self.add_error(
                'quantity',
                'This item is counted in whole units (e.g. pcs). Enter a whole number.',
            )
        else:
            cleaned['quantity'] = normalized
        return cleaned

    def save(self, commit=True):
        # A different item must not keep the previous item's cost.
        if self.instance.pk and 'item' in self.changed_data:
            self.instance.unit_cost = Decimal('0.00')
        return super().save(commit=commit)


def consumable_line_is_empty(cleaned_data):
    """True when a request line has no item selected (a placeholder row)."""
    if not cleaned_data or cleaned_data.get('DELETE'):
        return False
    return not cleaned_data.get('item')


class ConsumableRequestItemInlineFormSet(forms.BaseInlineFormSet):
    """Ignore item-less placeholder rows and require at least one real item."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        real_lines = 0
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get('DELETE'):
                continue
            if consumable_line_is_empty(form.cleaned_data):
                if form.instance.pk:
                    form.cleaned_data['DELETE'] = True
                continue
            real_lines += 1
        if real_lines == 0:
            raise forms.ValidationError('Add at least one item to the request.')

    def save_new_objects(self, commit=True):
        self.new_objects = []
        for form in self.extra_forms:
            if not form.has_changed():
                continue
            if not form.cleaned_data or form.cleaned_data.get('DELETE'):
                continue
            if consumable_line_is_empty(form.cleaned_data):
                continue
            self.new_objects.append(self.save_new(form, commit=commit))
            if not commit:
                self.saved_forms.append(form)
        return self.new_objects


ConsumableRequestItemFormSet = forms.inlineformset_factory(
    ConsumableRequest,
    ConsumableRequestItem,
    form=ConsumableRequestItemForm,
    formset=ConsumableRequestItemInlineFormSet,
    extra=0,
    can_delete=True,
    min_num=1,
)


class ConsumableRequestApproveForm(forms.Form):
    """Admin form for approving/dispensing requests."""
    warehouse = forms.ModelChoiceField(
        queryset=Warehouse.objects.none(),
        widget=forms.Select(attrs={'class': 'form-select'}),
        required=True,
        label='Dispense From Warehouse',
        empty_label='-- Select Warehouse --'
    )
    admin_notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
        label='Admin Notes'
    )
    
    def __init__(self, *args, item=None, quantity=None, consumable_request=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.no_stock_available = False
        self.stock_info = []
        
        items_to_check = []
        if consumable_request:
            items_to_check = consumable_request.get_items_for_dispense()
            if consumable_request.project_id:
                self.fields['warehouse'].required = False
                self.fields['warehouse'].label = 'Preferred warehouse (optional)'
                self.fields['warehouse'].queryset = Warehouse.objects.filter(
                    is_active=True, status='active'
                )
                self.fields['warehouse'].help_text = (
                    'Stock is delivered from the linked project Items page after approval.'
                )
                return
        elif item and quantity:
            items_to_check = [(item, quantity)]
        
        if items_to_check:
            from apps.inventory.serial_stock import item_available_qty

            # Find warehouses that have stock for ALL items
            warehouse_ids = None
            for itm, qty in items_to_check:
                if itm.track_by_serial:
                    wh_ids = set()
                    for wh in Warehouse.objects.filter(is_active=True, status='active'):
                        if item_available_qty(itm, warehouse=wh) >= qty:
                            wh_ids.add(wh.pk)
                else:
                    wh_ids = set(Stock.objects.filter(
                        item=itm,
                        quantity__gte=qty,
                        warehouse__status='active',
                        warehouse__is_active=True
                    ).values_list('warehouse_id', flat=True))
                warehouse_ids = wh_ids if warehouse_ids is None else warehouse_ids & wh_ids
            
            if warehouse_ids:
                self.fields['warehouse'].queryset = Warehouse.objects.filter(
                    id__in=warehouse_ids, is_active=True, status='active'
                )
            else:
                self.no_stock_available = True
                self.fields['warehouse'].queryset = Warehouse.objects.filter(
                    is_active=True, status='active'
                )
                self.fields['warehouse'].help_text = 'WARNING: No warehouse has sufficient stock for all items!'
        else:
            self.fields['warehouse'].queryset = Warehouse.objects.filter(
                is_active=True, status='active'
            )


class ConsumableRequestRejectForm(forms.Form):
    """Form for rejecting a request."""
    reason = forms.CharField(
        required=True,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
        label='Rejection Reason'
    )


# ============ STOCK TRANSFER FORM ============

class StockTransferForm(forms.Form):
    """Form for manual stock transfers between warehouses."""
    item = forms.ModelChoiceField(
        queryset=Item.objects.none(),
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_transfer_item'}),
        required=True,
        empty_label="Select an item..."
    )
    from_warehouse = forms.ModelChoiceField(
        queryset=Warehouse.objects.none(),
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_from_warehouse'}),
        required=True,
        empty_label="Select source warehouse...",
        label='From Warehouse'
    )
    to_warehouse = forms.ModelChoiceField(
        queryset=Warehouse.objects.none(),
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_to_warehouse'}),
        required=True,
        empty_label="Select destination warehouse...",
        label='To Warehouse'
    )
    quantity = forms.DecimalField(
        max_digits=15,
        decimal_places=2,
        min_value=0.01,
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'placeholder': '0.00'})
    )
    reference = forms.CharField(
        max_length=200,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g., Transfer request #123'})
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Reason for transfer...'})
    )
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['item'].queryset = Item.usable().filter(item_type='product').order_by('name')
        self.fields['from_warehouse'].queryset = Warehouse.objects.filter(
            is_active=True, status='active'
        ).order_by('name')
        self.fields['to_warehouse'].queryset = Warehouse.objects.filter(
            is_active=True, status='active'
        ).order_by('name')
    
    def clean(self):
        cleaned_data = super().clean()
        from apps.inventory.quantity import check_whole_quantity

        check_whole_quantity(self, cleaned_data, item_field='item')
        from_wh = cleaned_data.get('from_warehouse')
        to_wh = cleaned_data.get('to_warehouse')
        item = cleaned_data.get('item')
        quantity = cleaned_data.get('quantity')
        
        if from_wh and to_wh and from_wh == to_wh:
            raise forms.ValidationError("Source and destination warehouses must be different.")
        
        if item and from_wh and quantity:
            try:
                stock = Stock.objects.get(item=item, warehouse=from_wh)
                if stock.quantity < quantity:
                    raise forms.ValidationError(
                        f"Insufficient stock in {from_wh.name}. "
                        f"Available: {stock.quantity}, Requested: {quantity}"
                    )
            except Stock.DoesNotExist:
                raise forms.ValidationError(
                    f"No stock record for {item.name} in {from_wh.name}."
                )
        
        return cleaned_data


# ============ CONDITION CHANGE FORM ============

class ItemConditionForm(forms.Form):
    """Form for changing an item's condition status."""
    condition_status = forms.ChoiceField(
        choices=Item.CONDITION_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'}),
        label='New Condition'
    )
    condition_notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Reason for status change...'}),
        label='Notes'
    )

