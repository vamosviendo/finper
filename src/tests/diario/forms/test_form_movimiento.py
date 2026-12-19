import pytest
from django.core.exceptions import NON_FIELD_ERRORS
from django.forms.widgets import DateInput

from diario.forms import FormMovimiento
from diario.models import CuentaInteractiva, Moneda, Dia, Movimiento
from utils import errors
from utils.helpers_tests import dividir_en_dos_subcuentas


# Fixtures

@pytest.fixture
def formmov(cuenta: CuentaInteractiva, dia: Dia) -> FormMovimiento:
    return FormMovimiento(data={
        'fecha': dia.fecha,
        'concepto': 'movimiento bien formado',
        'importe': 150,
        'cta_entrada': cuenta,
        'moneda': cuenta.moneda,
    })


@pytest.fixture
def formmov_distintas_monedas(
        cuenta_en_dolares: CuentaInteractiva,
        cuenta_en_euros: CuentaInteractiva,
        dolar: Moneda,
        dia: Dia) -> FormMovimiento:
    return FormMovimiento(data={
        'fecha': dia.fecha,
        'concepto': 'movimiento entre distintas monedas',
        'cotizacion': 1.2,
        'importe': 150,
        'cta_entrada': cuenta_en_euros,
        'cta_salida': cuenta_en_dolares,
        'moneda': dolar,
    })


# Tests

def test_acepta_movimientos_bien_formados(formmov, formmov_distintas_monedas):
    assert formmov.is_valid(), f"Form no válido: {formmov.errors.as_data()}"
    assert formmov_distintas_monedas.is_valid(), f"Form no válido: {formmov.errors.as_data()}"


def test_no_acepta_movimientos_sin_cuentas(formmov):
    formmov.data.pop('cta_entrada')
    assert not formmov.is_valid()
    assert errors.CUENTA_INEXISTENTE in formmov.errors[NON_FIELD_ERRORS]


def test_no_acepta_cuentas_de_entrada_y_salida_iguales(formmov, cuenta):
    formmov.data.update({'cta_salida': cuenta})
    assert not formmov.is_valid()
    assert errors.CUENTAS_IGUALES in formmov.errors[NON_FIELD_ERRORS]


def test_no_acepta_conceptos_reservados(formmov):
    for c in ['movimiento correctivo',
              'Movimiento Correctivo',
              'MOVIMIENTO CORRECTIVO', ]:
        formmov.data.update({'concepto': c})
        assert \
            not formmov.is_valid(), \
            f'El concepto reservado "{c}" no debe pasar la verificación.'
        assert \
            f'El concepto "{c.lower()}" está reservado para su uso ' \
            f'por parte del sistema' in \
            formmov.errors['concepto']


def test_si_da_error_mov_sin_cuentas_no_da_error_cuentas_iguales(formmov):
    formmov.data.pop('cta_entrada')
    assert not formmov.is_valid()
    assert errors.CUENTAS_IGUALES not in formmov.errors[NON_FIELD_ERRORS]


def test_toma_fecha_del_ultimo_dia_con_movimientos_por_defecto(formmov, entrada, salida_posterior, dia_tardio):
    formmov.data.pop('fecha')
    assert formmov.fields['fecha'].initial() == salida_posterior.dia.fecha


def test_toma_fecha_de_la_instancia_en_modificacion(entrada, salida_posterior):
    formmov = FormMovimiento(instance=entrada)
    assert formmov.fields['fecha'].initial == entrada.fecha


def test_fecha_usa_widget_DateInput(formmov):
    assert type(formmov.fields['fecha'].widget) is DateInput


@pytest.mark.parametrize("campo", Movimiento.form_fields)
def test_muestra_campos_necesarios(campo):
    formmov = FormMovimiento()
    assert campo in formmov.fields.keys()


def test_campo_genera_deuda_seleccionado_por_defecto():
    formmov = FormMovimiento()
    assert formmov.fields['genera_deuda'].initial is True


def test_campo_genera_deuda_no_seleccionado_si_instancia_no_tiene_contramovimiento(donacion):
    formmov = FormMovimiento(instance=donacion)
    assert formmov.fields['genera_deuda'].initial is False


def test_campo_genera_deuda_aparece_seleccionado_si_instancia_tiene_contramovimiento(credito):
    formmov = FormMovimiento(instance=credito)
    assert formmov.fields['genera_deuda'].initial is True


def test_campo_genera_deuda_no_seleccionado_en_movimiento_entre_titulares_no_genera_movimiento_credito(
        mocker, formmov, cuenta_ajena):
    mock_crear_movimiento_credito = mocker.patch(
        'diario.forms.Movimiento._crear_movimiento_credito')
    formmov.data.update({'cta_salida': cuenta_ajena, 'genera_deuda': False})
    formmov.full_clean()
    formmov.save()
    mock_crear_movimiento_credito.assert_not_called()


def test_campo_moneda_muestra_monedas_existentes(peso, dolar, euro):
    formmov = FormMovimiento()
    assert [c[1] for c in formmov.fields['moneda'].choices] == [m.nombre for m in (peso, dolar, euro)]


def test_campo_moneda_muestra_moneda_base_como_valor_por_defecto(mock_moneda_base):
    formmov = FormMovimiento()
    assert formmov.fields['moneda'].initial == Moneda.tomar(sk=mock_moneda_base)


def test_guarda_cotizacion(formmov_distintas_monedas):
    formmov_distintas_monedas.is_valid()
    formmov_distintas_monedas.save()
    assert formmov_distintas_monedas.instance.cotizacion == formmov_distintas_monedas.cleaned_data["cotizacion"]


def test_si_no_se_ingresa_cotizacion_calcula_cotizacion_desde_monedas(formmov_distintas_monedas, dolar, euro):
    formmov_distintas_monedas.data["cotizacion"] = 0.0
    formmov_distintas_monedas.is_valid()
    formmov_distintas_monedas.save()

    instance = formmov_distintas_monedas.instance
    assert instance.cotizacion == dolar.cotizacion_en_al(euro, fecha=instance.fecha, compra=True)


@pytest.mark.parametrize("campo", ["cta_entrada", "cta_salida"])
def test_campos_de_cuenta_muestran_solo_cuentas_interactivas_activas(
        campo, cuenta, cuenta_inactiva, cuenta_acumulativa):
    formmov = FormMovimiento()
    opciones = formmov.fields[campo].queryset
    assert cuenta in opciones
    assert cuenta_inactiva not in opciones
    assert cuenta_acumulativa not in opciones


def test_movimiento_nuevo_no_muestra_acumulativas_ni_deshabilita_campos(cuenta_acumulativa):
    formmov = FormMovimiento()
    for campo in ("cta_entrada", "cta_salida"):
        assert cuenta_acumulativa not in formmov.fields[campo].queryset
        assert not formmov.fields[campo].disabled


@pytest.mark.parametrize("campo", ["cta_entrada", "cta_salida"])
def test_cuenta_acumulativa_actual_se_muestra_y_se_deshabilita(
        campo, entrada, salida):
    mov = entrada if campo == "cta_entrada" else salida
    cuenta = dividir_en_dos_subcuentas(getattr(mov, campo))
    mov = Movimiento.tomar(pk=mov.pk)
    formmov = FormMovimiento(instance=mov)
    campo_form = formmov.fields[campo]
    assert cuenta in campo_form.queryset
    assert campo_form.disabled


@pytest.mark.parametrize(
    "campo, etiqueta",
    [("cta_entrada", "Entra en"), ("cta_salida", "Sale de")],
)
def test_campos_de_cuenta_tienen_etiqueta_personalizada(campo, etiqueta):
    formmov = FormMovimiento()
    assert formmov.fields[campo].label == etiqueta


@pytest.mark.parametrize("campo", ["cta_entrada", "cta_salida"])
def test_campos_de_cuenta_tienen_opcion_nula_con_guiones(campo):
    campo_form = FormMovimiento().fields[campo]
    assert campo_form.empty_label == "--------------"
    assert campo_form.choices[0] == ("", "--------------")


def test_cuenta_acumulativa_actual_no_se_muestra_en_el_otro_campo(entrada):
    cuenta = dividir_en_dos_subcuentas(entrada.cta_entrada)
    entrada = Movimiento.tomar(pk=entrada.pk)
    formmov = FormMovimiento(instance=entrada)
    otro_campo = formmov.fields["cta_salida"]
    assert cuenta not in otro_campo.queryset
    assert not otro_campo.disabled


def test_cuenta_interactiva_actual_no_incluye_acumulativas_ni_deshabilita_campo(
        entrada, cuenta_acumulativa):
    formmov = FormMovimiento(instance=entrada)
    campo = formmov.fields["cta_entrada"]
    assert entrada.cta_entrada in campo.queryset
    assert cuenta_acumulativa not in campo.queryset
    assert not campo.disabled
