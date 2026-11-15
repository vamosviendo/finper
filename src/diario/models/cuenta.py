from __future__ import annotations

from datetime import date
from typing import cast, Optional, Self, List, Sequence, Set, TYPE_CHECKING, Iterable

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import EmptyResultSet, ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.db.models import Q
from django.urls import reverse

from diario.consts import *
from diario.fields import CaseInsensitiveCharField
from diario.models.dia import Dia
from diario.models.moneda import Moneda
from diario.models.movimiento import Movimiento
from diario.models.saldo_diario import SaldoDiario
from diario.models.titular import Titular
from diario.settings_app import MONEDA_BASE, TITULAR_PRINCIPAL
from vvmodel.cleaners import Cleaner
from diario.utils.utils_moneda import id_moneda_base
from utils import errors
from vvmodel.managers import PolymorphManager
from vvmodel.models import PolymorphModel

if TYPE_CHECKING:
    from diario.models.movimiento import MovimientoManager


alfaminusculas = RegexValidator(
    r'^[0-9a-z_\-]*$', 'Solamente caracteres alfanuméricos y guiones')


def signo(condicion):
    return 1 if condicion else -1


class CuentaManager(PolymorphManager):
    def get_by_natural_key(self, sk):
        return self.get(sk=sk)


class CuentaCleaner(Cleaner):
    def __init__(self, obj: Cuenta, omitir: Iterable[str] | None = None):
        super().__init__(obj=obj, omitir=omitir)
        self._moneda_asignada = False

    def toma_moneda_base_por_defecto(self):
        if not self._moneda_asignada and self.obj.moneda is None:
            try:
                self.obj.moneda = Moneda.tomar(pk=id_moneda_base())
                self._moneda_asignada = True
            except errors.ErrorMonedaBaseInexistente:
                self.obj.moneda = Moneda.crear(
                    sk=MONEDA_BASE, nombre=MONEDA_BASE
                )
                self._moneda_asignada = True

    def no_puede_cambiar_de_cta_madre(self):
        self.obj.impedir_cambio('cta_madre')

    def no_puede_cambiar_de_moneda(self):
        self.obj.impedir_cambio('moneda')

    def no_puede_tener_cuenta_interactiva_como_madre(self):
        if self.obj.cta_madre and self.obj.cta_madre.es_interactiva:
            raise errors.ErrorTipo(
                f'Cuenta interactiva "{self.obj.cta_madre }" no puede ser madre'
            )

    def fecha_de_creacion_no_puede_ser_anterior_a_fecha_de_conversion(self):
        if self.obj.tiene_madre() and self.obj.fecha_creacion < self.obj.cta_madre.fecha_conversion:
            raise errors.ErrorFechaAnteriorACuentaMadre

    def no_se_puede_desactivar_si_su_saldo_no_es_cero(self):
        if self.obj.activa is False and self.obj.saldo() != 0:
            raise errors.ErrorCuentaInactivaConSaldo


class CuentaInteractivaCleaner(Cleaner):
    def corregir_titular_vacio(self):
        if self.obj.titular is None:
            try:
                titular = Titular.tomar(sk=TITULAR_PRINCIPAL)
            except Titular.DoesNotExist:
                raise errors.ErrorTitularPorDefectoInexistente
            self.obj.titular = titular

    def no_puede_cambiar_de_titular(self):
        self.obj.impedir_cambio('titular')

    def fecha_de_creacion_no_puede_ser_anterior_a_fecha_de_alta_de_titular(self):
        if self.obj.fecha_creacion < self.obj.titular.fecha_alta:
            raise errors.ErrorFechaAnteriorAAltaTitular(
                message=f'Fecha de creación de cuenta "{self.obj.nombre}" ({self.obj.fecha_creacion}) '
                        f'anterior a fecha de alta de titular "{self.obj.titular.nombre}" '
                        f'({self.obj.titular.fecha_alta})'
            )


class CuentaAcumulativaCleaner(Cleaner):
    def debe_tener_subcuentas(self):
        if self.obj.es_acumulativa and self.obj.subcuentas.count()== 0:
            raise errors.ErrorTipo(errors.CUENTA_ACUMULATIVA_SIN_SUBCUENTAS)
        # super()._chequear_incongruencias_de_clase()

    def fecha_creacion_no_puede_ser_posterior_a_fecha_conversion(self):
        if self.obj.fecha_creacion > self.obj.fecha_conversion:
            raise errors.ErrorFechaCreacionPosteriorAConversion(
                f"La fecha de creación de la cuenta {self.obj.nombre} "
                f"({self.obj.fecha_creacion}) no puede ser posterior a su "
                f"fecha de conversión ({self.obj.fecha_conversion})"
            )

    def fecha_de_conversion_no_puede_ser_posterior_a_fecha_de_creacion_de_subcuenta(self):
        for cuenta in self.obj.subcuentas.all():
            if self.obj.fecha_conversion > cuenta.fecha_creacion:
                raise errors.ErrorFechaConversionPosteriorACreacionSubcuenta(
                    f"La fecha de conversión de la cuenta {self.obj.nombre} "
                    f"({self.obj.fecha_conversion}) no puede ser posterior a la "
                    f"fecha de creación de su subcuenta {cuenta.nombre} "
                    f"({cuenta.fecha_creacion})"
                )

    def fecha_de_conversion_no_puede_ser_anterior_a_fecha_de_ultimo_movimiento_como_interactiva(self):
        try:
            fecha_ultimo_mov_directo = self.obj.movs_directos().last().fecha
            fecha_conversion_anterior_a_ultimo_mov_directo = self.obj.fecha_conversion < fecha_ultimo_mov_directo
        except AttributeError:   # self.movs_directos().last() is None. No hay movimientos directos
            fecha_ultimo_mov_directo = None
            fecha_conversion_anterior_a_ultimo_mov_directo = False
        if fecha_conversion_anterior_a_ultimo_mov_directo:
            raise errors.ErrorMovimientoPosteriorAConversion(
                f'La fecha de conversión no puede ser anterior a la del '
                f'último movimiento de la cuenta ({fecha_ultimo_mov_directo})'
            )

    def no_se_puede_desactivar_si_sus_subcuentas_tienen_saldo(self):
        if not self.obj.activa:
            if not all(sc.saldo() == 0 for sc in self.obj.subcuentas.all()):
                raise errors.SaldoNoCeroException(
                    "No se puede desactivar cuenta si sus subcuentas tienen saldo"
                )

    def no_se_puede_activar_si_todas_las_subcuentas_estan_inactivas(self):
        todas_las_subcuentas_inactivas = all(x.activa == False for x in self.obj.subcuentas.all())
        if self.obj.activa and todas_las_subcuentas_inactivas:
            raise ValidationError(errors.CUENTA_ACUMULATIVA_ACTIVA_SUBCUENTAS_INACTIVAS)


class Cuenta(PolymorphModel):
    nombre = CaseInsensitiveCharField(max_length=100, unique=True)
    sk = models.CharField(
        max_length=20, unique=True, validators=[alfaminusculas])
    cta_madre = models.ForeignKey(
        'CuentaAcumulativa',
        related_name='subcuentas',
        null=True, blank=True,
        on_delete=models.CASCADE,
    )
    fecha_creacion = models.DateField(default=date.today)
    moneda = models.ForeignKey(Moneda, on_delete=models.CASCADE, null=True, blank=True)
    activa = models.BooleanField(default=True)

    entradas: MovimientoManager   # related name para Movimiento.cta_entrada
    salidas: MovimientoManager    # related name para Movimiento.cta_salida
    saldodiario_set: models.Manager["SaldoDiario"]  # related name para SaldoDiario.cuenta

    objects = CuentaManager()
    cleaner = CuentaCleaner

    class Meta:
        ordering = ('nombre', )

    def get_absolute_url(self) -> str:
        return reverse("cuenta", args=[self.sk])

    def get_edit_url(self) -> str:
        return reverse("cta_mod", args=[self.sk])

    def get_delete_url(self) -> str:
        return reverse("cta_elim", args=[self.sk])

    def get_toggle_url(self) -> str:
        return reverse("cta_desact", args=[self.sk])

    def get_url_with_mov(self, mov: Movimiento) -> str:
        return reverse("cuenta_movimiento", args=[self.sk, mov.sk])

    @classmethod
    def crear(cls, nombre: str, sk: str, cta_madre: 'CuentaAcumulativa' = None, finalizar=False, **kwargs) -> CuentaInteractiva:
        if finalizar:
            cuenta_nueva = super().crear(nombre=nombre, sk=sk,
                                         cta_madre=cta_madre, **kwargs)
        else:
            cuenta_nueva = CuentaInteractiva.crear(nombre=nombre, sk=sk,
                                                   cta_madre=cta_madre,
                                                   **kwargs)
        return cuenta_nueva

    def __str__(self):
        return self.nombre

    def natural_key(self):
        return (self.sk, )

    @property
    def sk_cta(self):
        return self.sk

    @property
    def es_interactiva(self) -> bool:
        return isinstance(self, CuentaInteractiva)

    @property
    def es_acumulativa(self) -> bool:
        return isinstance(self, CuentaAcumulativa)

    @property
    def es_cuenta_credito(self) -> bool:
        return self.has_not_none_attr('contracuenta')

    def sentido_en_mov(self, movimiento: Movimiento) -> str | None:
        return "entrada" if movimiento.cta_entrada == self else "salida" if movimiento.cta_salida == self else None

    def saldo_diario(self, dia: Dia) -> SaldoDiario | None:
        try:
            return SaldoDiario.tomar(dia=dia)
        except SaldoDiario.DoesNotExist:
            return None

    def saldo_en_mov(self, movimiento: Movimiento) -> float:
        movs_dia = movimiento.dia.movs(self)
        movs_posteriores = movs_dia.filter(orden_dia__gt=movimiento.orden_dia)
        suma_importes_posteriores = sum(x.importe_cta(self.sentido_en_mov(x)) for x in movs_posteriores)
        saldo_diario = SaldoDiario.filtro(cuenta=self, dia__fecha__lte=movimiento.dia.fecha).last()
        try:
            importe_sd = saldo_diario.importe
        except AttributeError:
            importe_sd = 0

        return importe_sd - suma_importes_posteriores

    def saldo(
            self,
            movimiento: Movimiento = None,
            dia: Dia = None,
            moneda: Moneda = None,
            compra: bool = False) -> float:
        # El argumento "compra" se refiere a self.moneda, no al argumento moneda.
        # Por lo tanto, para calcular la cotización, se toma el opuesto de compra (not compra)

        if dia and movimiento and movimiento.dia != dia:
            raise ValueError(f"Se recibieron día {dia} y movimiento de otro día ({movimiento.dia})")

        fecha = movimiento.fecha if movimiento else dia.fecha if dia else date.today()
        try:
            cotizacion = self.moneda.cotizacion_en_al(moneda, fecha, not compra) if moneda else 1
        except EmptyResultSet:
            cotizacion = 1

        if movimiento:
            return round(self.saldo_en_mov(movimiento) * cotizacion, 2)
        if dia:
            try:
                saldo = self.saldodiario_set.get(dia=dia)
            except SaldoDiario.DoesNotExist:
                saldo = SaldoDiario.anterior_a(cuenta=self, dia=dia)
        else:
            try:
                saldo = self.ultimo_saldo
            except ValueError:  # Cuenta no persistida. No tiene último saldo.
                saldo = 0

        try:
            return round(saldo.importe * cotizacion, 2)
        except AttributeError:
            return 0

    @property
    def cotizacion(self) -> float:
        return self.moneda.cotizacion

    @transaction.atomic
    def recalcular_saldos_diarios(self, desde: Dia | None = None):
        filtro = {"dia__gte": desde} if desde else None
        saldos = self.saldodiario_set.filter(**filtro) if filtro \
            else self.saldodiario_set.all()
        movimientos = self.movs().filter(**filtro) if filtro else self.movs()

        for saldo in saldos:
            saldo.delete()

        for mov in movimientos:
            SaldoDiario.calcular(
                mov,
                "cta_entrada" if self == mov.cta_entrada else "cta_salida"
            )

    @property
    def ultimo_saldo(self) -> SaldoDiario:
        return self.saldodiario_set.last()

    def clean_save(
            self, exclude=None, validate_unique=True, validate_constraints=True, omitir=None,
            force_insert=False, force_update=False, using=None, update_fields=None,
            **kwargs
    ):
        self.full_clean(exclude, validate_unique, validate_constraints, omitir)
        self.save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
            **kwargs
        )

    def clean_fields(self, exclude: Sequence[str] = None):
        self._pasar_sk_a_minuscula()
        super().clean_fields(exclude=exclude)

    @transaction.atomic
    def save(self, *args, **kwargs):
        adcm = kwargs.pop("altera_ctas_parientes", True)

        if adcm:
            self._activar_o_desactivar_cuenta_madre()

        super().save(*args, **kwargs)

    def delete(self, esta_siendo_convertida=False, *args, **kwargs):
        if self.saldo() != 0:
            raise errors.SaldoNoCeroException
        if self.movs().exists() and not esta_siendo_convertida:
            raise errors.ExistenMovimientosException
        super().delete(*args, **kwargs)

    def movs(self, order_by: list[str] = None) -> models.QuerySet[Movimiento]:
        order_by = order_by or ['dia', 'orden_dia']
        movs = self.entradas.all() | self.salidas.all()
        return movs.order_by(*order_by)

    def dias(self) -> models.QuerySet[Dia]:
        """ Devuelve días en los que haya movimientos propios y de sus subcuentas
            ordenados por fecha. Optimizada para usar 2 queries en vez de N+1
        """
        if self.es_acumulativa:
            ids_cuentas = list(self.arbol_de_subcuentas()) + [self]
        else:
            ids_cuentas = [self]

        return Dia.filtro(
            id__in=Movimiento.filtro(
                Q(cta_entrada__in=ids_cuentas) | Q(cta_salida__in=ids_cuentas)
            ).values_list("dia_id", flat=True).distinct()
        ).order_by("fecha")

    def movs_en_fecha(self, dia: Dia) -> models.QuerySet[Movimiento]:
        """ Devuelve movimientos propios y de sus subcuentas en una fecha dada.
        Ver comentario anterior."""
        return self.movs().filter(dia=dia)

    def cantidad_movs(self) -> int:
        return self.entradas.count() + self.salidas.count()

    def total_movs(self) -> float:
        """ Devuelve suma de los importes de los movimientos de la cuenta"""
        total_entradas = sum([x.importe_cta_entrada for x in self.entradas.all()])
        total_salidas = sum([x.importe_cta_salida for x in self.salidas.all()])

        return round(total_entradas + total_salidas, 2)

    def tiene_madre(self) -> bool:
        return self.cta_madre is not None

    def tomar_del_sk(self) -> Self:
        return Cuenta.tomar_o_nada(sk=self.sk)

    def hermanas(self) -> Optional[models.QuerySet[Self]]:
        if self.cta_madre:
            return self.cta_madre.subcuentas.all().exclude(pk=self.pk)
        return None

    def ancestros(self) -> list[Self]:
        cta_madre = self.cta_madre
        lista_ancestros = []

        while cta_madre:
            lista_ancestros.append(cta_madre)
            cta_madre = cta_madre.cta_madre

        return lista_ancestros

    # Métodos protegidos

    def _pasar_sk_a_minuscula(self):
        if self.sk:
            self.sk = self.sk.lower()

    def _activar_o_desactivar_cuenta_madre(self):
        """ Si está inactiva y todas sus hermanas están inactivas, desactivar cuenta madre
            Si está activa o hay al menos una de sus hermanas activa, activar cuenta madre
        """
        if not self._state.adding and self.tiene_madre():
            if not self.activa:
                desactiva = all(not hermana.activa for hermana in self.hermanas())
                if desactiva:
                    self.cta_madre.activa = False
                    self.cta_madre.full_clean()
                    self.cta_madre.save(altera_ctas_parientes=False)
            else:
                self.cta_madre.activa = True
                self.cta_madre.clean_save(
                    omitir=[
                        "no_se_puede_activar_si_todas_las_subcuentas_estan_inactivas",
                        "fecha_de_conversion_no_puede_ser_posterior_a_fecha_de_creacion_de_subcuenta",
                    ],
                    altera_ctas_parientes=False,
                )

class CuentaInteractiva(Cuenta):

    _contracuenta = models.OneToOneField(
        'diario.CuentaInteractiva',
        null=True, blank=True,
        related_name='_cuentacontra',
        on_delete=models.CASCADE
    )
    titular = models.ForeignKey('diario.Titular',
                                related_name='cuentas',
                                on_delete=models.CASCADE,
                                null=True,
                                blank=True)

    _cuentacontra: CuentaManager["CuentaInteractiva"]    # related name para campo _contracuenta

    form_fields = ('nombre', 'sk', 'titular', 'fecha_creacion', 'moneda', )
    cleaner = CuentaInteractivaCleaner

    @classmethod
    @transaction.atomic
    def crear(cls, nombre: str, sk: str, cta_madre: Cuenta = None, saldo: float = None, **kwargs) -> Self:

        cuenta_nueva = super().crear(nombre=nombre, sk=sk,
                                     cta_madre=cta_madre, finalizar=True,
                                     **kwargs)

        if saldo and float(saldo) != 0.0:
            Movimiento.crear(
                concepto=f'Saldo inicial de {cuenta_nueva.nombre}',
                importe=saldo,
                cta_entrada=cuenta_nueva,
                fecha=cuenta_nueva.fecha_creacion,
                moneda=cuenta_nueva.moneda,
            )

        return cuenta_nueva

    def limpiar(self, omitir=None, **kwargs):
        super().limpiar(cleaner = super().cleaner, omitir=omitir)
        omitir = omitir or []
        self.cleaner(obj=self, omitir=omitir).procesar()

    @property
    def contracuenta(self) -> Optional[Self]:
        """ En cuentas crédito, devuelve la cuenta crédito del titular
            de la cuenta contrapartida en el movimiento de crédito, o viceversa.
            En cuentas normales, devuelve None
        """
        if self._contracuenta:
            return self._contracuenta
        try:
            return self._cuentacontra
        except CuentaInteractiva._cuentacontra.RelatedObjectDoesNotExist:
            # no es cuenta crédito
            return None

    @transaction.atomic
    def agregar_mov_correctivo(self) -> Optional[Movimiento]:
        if self.saldo_ok():
            return None
        saldo = self.ultimo_saldo
        importe = saldo.importe
        mov = Movimiento(concepto='Movimiento correctivo')
        mov.importe = self.saldo() - self.total_movs()
        if mov.importe < 0:
            mov.importe = -mov.importe
            mov.cta_salida = self
        else:
            mov.cta_entrada = self
        try:
            mov.full_clean()
        except TypeError:
            raise TypeError(f'Error en mov {mov}')
        mov.save()
        saldo = self.ultimo_saldo
        saldo.importe = importe
        saldo.save()
        return mov

    def saldo_ok(self) -> bool:
        return self.saldo() == self.total_movs()

    @transaction.atomic
    def dividir_entre(
            self,
            *subcuentas: dict[str, str | float] | Sequence[str | float],
            fecha: date = None
    ) -> List[Self]:
        fecha = fecha or date.today()

        if fecha < self.fecha_creacion:
            raise errors.ErrorFechaCreacionPosteriorAConversion

        try:
            if fecha < self.movs().last().fecha:
                raise errors.ErrorMovimientoPosteriorAConversion
        except AttributeError:
            pass

        if not self.saldo_ok():
            raise ValidationError(
                f'Saldo de cuenta "{self.nombre}" no coincide con sus movimientos. '
                f'Saldo: {self.saldo()} - Total movimientos: {self.total_movs()}'
            )

        cuentas_limpias = self._ajustar_subcuentas(subcuentas)

        movimientos_incompletos = self._vaciar_saldo(cuentas_limpias, fecha)

        cta_madre = self._convertirse_en_acumulativa(fecha)

        cuentas_creadas = self._generar_subcuentas(
            cuentas_limpias, movimientos_incompletos, cta_madre, fecha
        )
        return cuentas_creadas

    def dividir_y_actualizar(self, *subcuentas: Sequence[dict | Sequence | int], fecha: date = None) -> Cuenta | CuentaAcumulativa:
        self.dividir_entre(*subcuentas, fecha=fecha)
        return self.tomar_del_sk()

    # Protected

    def _ajustar_subcuentas(self, subcuentas: Sequence[dict | Sequence]) -> List[dict]:
        """ Verificar que todas las subcuentas sean diccionarios y
            que todas tengan saldo y tomar las acciones correspondientes
            en caso de que no sea así."""
        if len(subcuentas) == 1 and type(subcuentas) in (list, tuple):
            subcuentas = subcuentas[0]

        subcuentas_limpias = list()

        for i, subcuenta in enumerate(subcuentas):

            dic_subcuenta = self._asegurar_dict(subcuenta)

            if ('titular' not in dic_subcuenta.keys()
                or dic_subcuenta['titular'] is None):
                dic_subcuenta.update({'titular': self.titular})

            # Completar subcuenta sin saldo
            if dic_subcuenta.get('saldo', None) is None:
                otras_subcuentas = subcuentas[:i] + subcuentas[i+1:]
                try:
                    total_otras_subcuentas = sum(
                        [float(x['saldo']) for x in otras_subcuentas]
                    )
                except TypeError:  # No es un dict. Suponemos iterable.
                    try:
                        total_otras_subcuentas = sum(
                            [float(x[2]) for x in otras_subcuentas]
                        )
                    except IndexError:  # Más de una subcuenta sin saldo
                        raise errors.ErrorDeSuma(
                            "Sólo se permite una subcuenta sin saldo."
                        )
                except KeyError:  # Más de una subcuenta sin saldo
                    raise errors.ErrorDeSuma

                dic_subcuenta['saldo'] = self.saldo() - total_otras_subcuentas

            # Si saldo no es float, convertir
            dic_subcuenta['saldo'] = float(dic_subcuenta['saldo'])
            subcuentas_limpias.append(dic_subcuenta)

        # En este punto suma saldos subcuentas debe ser igual a self.saldo()
        suma_saldos_subcuentas = sum([x['saldo'] for x in subcuentas_limpias])
        if suma_saldos_subcuentas != self.saldo():
            raise errors.ErrorDeSuma(
                f"Suma errónea. Saldos de subcuentas "
                f"deben sumar {self.saldo():.2f} (suman {suma_saldos_subcuentas})"
            )

        return subcuentas_limpias

    @staticmethod
    def _asegurar_dict(subcuenta: Sequence | dict) -> dict:
        """ Recibe un dict, lista o tupla con información de cuenta y
            los convierte a dict si es necesario."""
        if type(subcuenta) in (tuple, list):
            dic_subcuenta = {
                'nombre': subcuenta[0],
                'sk': subcuenta[1],
            }
            try:
                dic_subcuenta['saldo'] = subcuenta[2]
            except IndexError:  # subcuenta no tiene saldo
                dic_subcuenta['saldo'] = None
        else:
            dic_subcuenta = subcuenta

        return dic_subcuenta

    def _convertirse_en_acumulativa(self, fecha: date = None) -> CuentaAcumulativa:
        fecha = fecha or date.today()
        titular = self.titular
        pk_preservado = self.pk

        self.delete(keep_parents=True, esta_siendo_convertida=True)
        cuenta = Cuenta.objects.get_no_poly(pk=pk_preservado)
        cuenta_acumulativa = CuentaAcumulativa(cuenta_ptr_id=cuenta.pk)
        cuenta_acumulativa.__dict__.update(cuenta.__dict__)
        cuenta_acumulativa.content_type = ContentType.objects.get(
            app_label='diario', model='cuentaacumulativa'
        )
        cuenta_acumulativa.fecha_conversion = fecha
        cuenta_acumulativa._state.adding = True
        cuenta_acumulativa.titular_original = titular
        cuenta_acumulativa.save()
        return cuenta_acumulativa

    def _vaciar_saldo(self, cuentas_limpias: List[dict], fecha: date = None) -> List[Movimiento]:
        fecha = fecha or date.today()
        movimientos_incompletos = []

        for subcuenta in cuentas_limpias:
            saldo = subcuenta.pop('saldo')
            campo_cuenta, contracampo = (
                CTA_ENTRADA, CTA_SALIDA
            ) if saldo >= 0 else (
                CTA_SALIDA, CTA_ENTRADA
            )
            saldo = abs(saldo)
            dict_cuenta = {contracampo: self}

            try:
                movimientos_incompletos.append(Movimiento.crear(
                    fecha=fecha,
                    concepto="Traspaso de saldo",
                    detalle=f'Saldo pasado por {self.nombre.capitalize()} ' 
                            f'a nueva subcuenta '
                            f'{subcuenta["nombre"].lower().capitalize()}',
                    importe=saldo,
                    genera_deuda=subcuenta.pop('genera_deuda', True),
                    convierte_cuenta=campo_cuenta,
                    moneda=self.moneda,
                    **dict_cuenta
                ))
            except errors.ErrorImporteCero:
                # Si el saldo de la subcuenta es 0, no generar movimiento
                movimientos_incompletos.append(None)

        return movimientos_incompletos

    @staticmethod
    def _generar_subcuentas(
            cuentas_limpias: List[dict],
            movimientos_incompletos: List[Movimiento],
            cta_madre: CuentaAcumulativa,
            fecha: date
    ) -> List[CuentaInteractiva]:

        cuentas_creadas = list()

        for i, subcuenta in enumerate(cuentas_limpias):
            cuentas_creadas.append(
                Cuenta.crear(
                    **subcuenta,
                    cta_madre=cta_madre,
                    fecha_creacion=fecha,
                    moneda=cta_madre.moneda,
                )
            )

            if movimientos_incompletos[i] is not None:
                if movimientos_incompletos[i].cta_salida is not None:
                    movimientos_incompletos[i].cta_entrada = cuentas_creadas[i]
                elif movimientos_incompletos[i].cta_entrada is not None:
                    movimientos_incompletos[i].cta_salida = cuentas_creadas[i]
                movimientos_incompletos[i].save()

        return cuentas_creadas


class CuentaAcumulativa(Cuenta):

    fecha_conversion = models.DateField()
    titular_original = models.ForeignKey('diario.Titular',
                                related_name='ex_cuentas',
                                on_delete=models.CASCADE,)

    subcuentas: CuentaManager     # related name para Cuenta.cta_madre
    cleaner = CuentaAcumulativaCleaner

    @property
    def titulares(self) -> List[Titular]:
        titulares = []
        vistos = set()

        interactivas = list(
            CuentaInteractiva.filtro(cta_madre=self).select_related("titular")
        )
        for sc in interactivas:
            t = sc.titular
            if t.pk not in vistos:
                titulares.append(t)
                vistos.add(t.pk)

        acumulativas = list(
            CuentaAcumulativa.filtro(cta_madre=self)
        )
        for sc in acumulativas:
            for t in sc.titulares:
                if t.pk not in vistos:
                    titulares.append(t)
                    vistos.add(t.pk)

        return titulares

    def arbol_de_subcuentas(self) -> Set[Cuenta]:
        todas_las_subcuentas = set(self.subcuentas.all())
        for cuenta in self.subcuentas.all():
            if cuenta.es_acumulativa:
                todas_las_subcuentas.update(cuenta.arbol_de_subcuentas())
        return todas_las_subcuentas

    def saldo(
            self,
            movimiento: Movimiento | None = None,
            dia: Dia | None = None,
            moneda: Moneda | None = None,
            compra: bool = False,) -> float:

        fecha = movimiento.fecha if movimiento else dia.fecha if dia else date.today()
        try:
            cotizacion = self.moneda.cotizacion_en_al(moneda, fecha, not compra) if moneda else 1
        except EmptyResultSet:
            cotizacion = 1

        if movimiento:
            sks_ctas_mov = [
                movimiento.cta_entrada.sk if movimiento.cta_entrada else None,
                movimiento.cta_salida.sk if movimiento.cta_salida else None,
            ]
            if self.sk in sks_ctas_mov:  # La cuenta participó del movimiento cuando aún era interactiva
                return round(self.saldo_en_mov(movimiento) * cotizacion, 2)
        return round(
            sum([subc.saldo(movimiento=movimiento, dia=dia) for subc in self.subcuentas.all()]) * cotizacion,
            2
        )

    def limpiar(self, omitir=None, **kwargs):
        super().limpiar(cleaner=super().cleaner, omitir=omitir)
        omitir = omitir or []
        self.cleaner(obj=self, omitir=omitir).procesar()

    def manejar_cambios(self):
        if self._state.adding:
            return
        vieja = CuentaAcumulativa.tomar(pk=self.pk)
        if self.fecha_conversion != vieja.fecha_conversion:
            for mov in self.movs_conversion():
                if mov.fecha != self.fecha_conversion:
                    mov.fecha = self.fecha_conversion
                    mov.save()

    @transaction.atomic
    def save(self, *args, **kwargs):
        ds = kwargs.pop("altera_ctas_parientes", True)
        self.manejar_cambios()
        if ds:
            self._desactivar_subcuentas()

        super().save(*args, altera_ctas_parientes=False, **kwargs)

    def movs(self, order_by: list[str] = None) -> models.QuerySet[Movimiento]:
        """ Devuelve movimientos propios y de sus subcuentas"""
        order_by = order_by or ["dia", "orden_dia"]
        result = super().movs(order_by=order_by)
        for sc in self.subcuentas.all():
            result = result | sc.movs(order_by=order_by)
        return result.order_by(*order_by)

    def movs_directos(self, order_by: list[str] = None) -> models.QuerySet[Movimiento]:
        """ Devuelve entradas y salidas de la cuenta sin los de sus subcuentas
        """
        order_by = order_by or ["dia", "orden_dia"]
        return super().movs(order_by=order_by)

    def movs_directos_en_fecha(self, dia: Dia) -> models.QuerySet[Movimiento]:
        """ Devuelve movimientos directos de la cuenta en una fecha dada"""
        return self.movs_directos().filter(dia=dia)

    def fecha_ultimo_mov_directo(self) -> Optional[date]:
        try:
            return self.movs_directos().order_by('dia').last().fecha
        except AttributeError:
            return None

    def movs_conversion(self) -> models.QuerySet[Movimiento]:
        return self.movs().filter(convierte_cuenta__in=campos_cuenta)

    def movs_no_conversion(self) -> models.QuerySet[Movimiento]:
        return self.movs().filter(convierte_cuenta=None)

    def agregar_subcuenta(self, nombre: str, sk: str, titular: Titular, fecha: date = None) -> CuentaInteractiva:
        return Cuenta.crear(
            nombre=nombre,
            sk=sk,
            cta_madre=self,
            titular=titular,
            fecha_creacion=fecha or date.today(),
            moneda=self.moneda,
        )

    def recalcular_saldos_diarios(self, desde: Dia | None = None):
        raise AttributeError("No se permite recalcular saldos de cuenta acumulativa")

    # Protected

    def _desactivar_subcuentas(self):
        if not self.activa:
            for sc in self.subcuentas.all():
                sc = cast(Cuenta, sc)
                sc.activa = False
                sc.full_clean()
                sc.save(altera_ctas_parientes=False)
