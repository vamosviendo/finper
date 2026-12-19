import warnings
from datetime import date
from typing import List

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from diario.models import Cotizacion, Cuenta, CuentaAcumulativa, \
    CuentaInteractiva, Dia, Moneda, Movimiento, Titular
from diario.settings_app import TITULAR_PRINCIPAL, MONEDA_BASE

from utils.iterables import hay_mas_de_un_none_en


class FormCuenta(forms.ModelForm):
    sk = forms.CharField(max_length=20)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['fecha_creacion'].initial = timezone.now().date()
        self.fields['titular'].initial = Titular.tomar(sk=TITULAR_PRINCIPAL)
        self.fields['moneda'].initial = Moneda.tomar(sk=MONEDA_BASE)
        if self.instance:
            self.fields["sk"].initial = self.instance.sk

        self.fields['moneda'].required = False

    class Meta:
        model = CuentaInteractiva
        fields = CuentaInteractiva.form_fields
        widgets = {
            'fecha_creacion': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
        }

    def clean_sk(self) -> str:
        data = self.cleaned_data.get('sk')
        if data.startswith('_'):
            raise forms.ValidationError(
                'No se permite guión bajo inicial en sk', code='guionbajo')

        return data

    def save(self, commit=True):
        cuenta = super().save(commit=False)
        cuenta.sk = self.cleaned_data["sk"]
        if commit:
            cuenta.clean_save()
        return cuenta


class FormCrearSubcuenta(forms.Form):
    fecha = forms.DateField(
        initial=date.today(),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={'type': 'date'})
    )
    nombre = forms.CharField()
    sk = forms.CharField()
    titular = forms.ModelChoiceField(
        queryset=Titular.todes(),
        empty_label=None,
    )

    def __init__(self, *args, **kwargs):
        self.cuenta = CuentaAcumulativa.tomar(sk=kwargs.pop('cuenta'))
        super().__init__(*args, **kwargs)
        self.fields['titular'].initial = self.cuenta.titular_original

    def clean(self):
        self.cleaned_data = super().clean()
        self.cleaned_data['titular'] = \
            self.cleaned_data.get('titular') or self.cuenta.titular_original
        return self.cleaned_data

    def save(self):
        self.cuenta.agregar_subcuenta(**self.cleaned_data)
        return self.cuenta


class FormDividirCuenta(forms.Form):
    # TODO: Refactor
    fecha = forms.DateField(
        required=False,
        initial=date.today(),
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'})
    )
    form_0_nombre = forms.CharField()
    form_0_sk = forms.CharField()
    form_0_saldo = forms.FloatField(required=False)
    form_0_titular = forms.ModelChoiceField(
        queryset=Titular.todes(),
        required=False,
        empty_label=None,
    )
    form_0_genera_deuda = forms.BooleanField(
        required=False,
        initial=True,
        label="Genera deuda"
    )
    form_1_nombre = forms.CharField()
    form_1_sk = forms.CharField()
    form_1_saldo = forms.FloatField(required=False)
    form_1_titular = forms.ModelChoiceField(
        queryset=Titular.todes(),
        required=False,
        empty_label=None,
    )
    form_1_genera_deuda = forms.BooleanField(
        required=False,
        initial=True,
        label="Genera deuda",
    )

    def __init__(self, *args, cuenta, **kwargs):
        super().__init__(*args, **kwargs)
        self.cuenta_madre = CuentaInteractiva.tomar(sk=cuenta)
        self.subcuentas = []
        self.fecha = None
        self.fields['form_0_titular'].initial = self.cuenta_madre.titular
        self.fields['form_1_titular'].initial = self.cuenta_madre.titular

    def clean(self) -> List[dict]:
        cleaned_data = super().clean()
        cleaned_data['form_0_titular'] = \
            cleaned_data.get('form_0_titular') or self.cuenta_madre.titular
        cleaned_data['form_1_titular'] = \
            cleaned_data.get('form_1_titular') or self.cuenta_madre.titular

        self.subcuentas = [{
            'nombre': cleaned_data['form_0_nombre'],
            'sk': cleaned_data['form_0_sk'],
            'saldo': cleaned_data['form_0_saldo'],
            'titular': cleaned_data['form_0_titular'],
            'genera_deuda': cleaned_data['form_0_genera_deuda'],
        }, {
            'nombre': cleaned_data['form_1_nombre'],
            'sk': cleaned_data['form_1_sk'],
            'saldo': cleaned_data['form_1_saldo'],
            'titular': cleaned_data['form_1_titular'],
            'genera_deuda': cleaned_data['form_1_genera_deuda'],
        }]
        self.fecha = cleaned_data['fecha']
        saldos = [dicc.get('saldo') for dicc in self.subcuentas]
        if hay_mas_de_un_none_en(saldos):
            raise ValidationError('Sólo se permite una cuenta sin saldo')

        return self.subcuentas

    def save(self) -> CuentaAcumulativa:
        return self.cuenta_madre.dividir_y_actualizar(
            *self.subcuentas,
            fecha=self.fecha
        )


class FormMovimiento(forms.ModelForm):

    cotizacion = forms.FloatField(required=False, initial=0.0)
    importe = forms.FloatField(
        widget=forms.NumberInput(attrs={'step': 0.01})
    )
    genera_deuda = forms.BooleanField(
        required=False, initial=True, label="Genera deuda"
    )
    fecha = forms.DateField(
        initial=Dia.ultima_fecha_con_movimientos,
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
    )
    moneda = forms.ModelChoiceField(queryset=Moneda.todes(), empty_label=None)
    cta_entrada = forms.ModelChoiceField(
        queryset=CuentaInteractiva.filtro(activa=True),
        required=False,
        label="Entra en",
        empty_label="--------------",
    )
    cta_salida = forms.ModelChoiceField(
        queryset=CuentaInteractiva.filtro(activa=True),
        required=False,
        label="Sale de",
        empty_label="--------------",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._configurar_campos_cuenta()
        instance = kwargs.get('instance')
        if instance:
            self.fields['importe'].initial = instance.importe
            self.fields['cotizacion'].initial = instance.cotizacion
            self.fields['fecha'].initial = instance.fecha
        self.fields['moneda'].initial = Moneda.tomar(sk=MONEDA_BASE)

        try:
            if instance.id_contramov is None:
                self.fields['genera_deuda'].initial = False
        except AttributeError:  # form not bound - instance = None
            pass

    def _configurar_campos_cuenta(self):
        """ Si se modifica un movimiento en el cual interviene una cuenta
            acumulativa, esa cuenta se muestra en un campo deshabilitado.
        """
        cuentas_activas = CuentaInteractiva.filtro(activa=True)
        for nombre_campo in ("cta_entrada", "cta_salida"):
            campo = self.fields[nombre_campo]
            cuenta_actual = getattr(self.instance, nombre_campo, None)
            if cuenta_actual and cuenta_actual.como_subclase().es_acumulativa:
                campo.queryset = Cuenta.filtro(
                    pk__in=[
                        *[cuenta.pk for cuenta in cuentas_activas],
                        cuenta_actual.pk,
                    ]
                )
                campo.disabled = True
            else:
                campo.queryset = cuentas_activas

    class Meta:
        model = Movimiento
        fields = Movimiento.form_fields
        widgets = {
            'detalle': forms.TextInput,
        }

    def clean(self) -> dict:
        cleaned_data = super().clean()
        concepto = cleaned_data.get('concepto')
        if concepto.lower() == 'movimiento correctivo':
            self.add_error(
                'concepto',
                forms.ValidationError(
                    f'El concepto "{concepto}" está reservado para su uso '
                    f'por parte del sistema'
                )
            )
        return cleaned_data

    def save(self, *args, **kwargs) -> Movimiento:

        self.instance.importe = self.cleaned_data['importe']
        self.instance.fecha = self.cleaned_data['fecha']
        self.instance.genera_deuda = self.cleaned_data['genera_deuda']
        self.instance.cotizacion = self.cleaned_data['cotizacion'] or 0.0
        return super().save(*args, **kwargs)


class FormTitular(forms.ModelForm):
    sk = forms.CharField(max_length=100)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        instance = kwargs.get("instance")
        if instance:
            self.fields["sk"].initial = instance.sk

    class Meta:
        model = Titular
        fields = Titular.form_fields
        widgets = {
            'fecha_alta': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
        }

    def save(self, commit=True):
        titular = super().save(commit=False)
        titular.sk = self.cleaned_data["sk"]
        if commit:
            titular.clean_save()
        return titular


class FormMoneda(forms.ModelForm):
    sk = forms.CharField(max_length=100)
    plural = forms.CharField(max_length=100, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        instance: Moneda = kwargs.get('instance')
        if instance:
            self.fields['sk'].initial = instance.sk
            self.fields['plural'].initial = instance.plural

    class Meta:
        model = Moneda
        fields = Moneda.form_fields

    def save(self, *args, **kwargs) -> Moneda:
        self.instance.sk = self.cleaned_data['sk']
        self.instance.plural = self.cleaned_data['plural']

        return super().save(*args, **kwargs)


class FormCotizacion(forms.ModelForm):
    fecha = forms.DateField(
        initial=date.today(),
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
    )

    def __init__(self, *args, **kwargs):
        self.moneda = kwargs.pop("moneda", None)
        super().__init__(*args, **kwargs)
        if self.moneda is None and self.instance:
            try:
                self.moneda = Moneda.tomar(id=self.instance.moneda_id)
            except Moneda.DoesNotExist:
                warnings.warn("Cuidado. Form no ligado a instancia ni a moneda. Se declarará no válido")

    class Meta:
        model = Cotizacion
        fields = Cotizacion.form_fields

    def clean(self) -> dict:
        cleaned_data = super().clean()
        fecha = cleaned_data.get("fecha")

        if self.moneda is None:
            raise forms.ValidationError("Debe especificarse una moneda para la cotización")

        cotizacion_existente = Cotizacion.filtro(moneda=self.moneda, fecha=fecha).first()
        if cotizacion_existente and self.instance != cotizacion_existente:
            raise forms.ValidationError(
                "Ya existe una cotización para esta moneda en la fecha seleccionada"
            )

        return cleaned_data
