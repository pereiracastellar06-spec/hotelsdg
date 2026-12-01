from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hmac
import logging
import secrets
import smtplib
import time
from zoneinfo import ZoneInfo
from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.contrib.auth.hashers import check_password, identify_hasher, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.shortcuts import render, redirect
import random
from django.db import connection, IntegrityError, transaction
from django.core.paginator import Paginator  # Importar el paginador
from django.http import JsonResponse
from hotel_sol_guajira.models import (
    Huesped, Usuario, Rol, Habitacion, Promocion, Reserva, Tipo_habitacion,
    Hotel, Servicios, Pago, Servicio_reserva,
)
from django.db.models import DecimalField, ExpressionWrapper, Exists, F, OuterRef, Q, Sum, Avg, Count
from django.db.models.functions import Cast
from django.core.mail import send_mail
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_date

logger = logging.getLogger(__name__)

PASSWORD_RESET_SESSION_KEY = 'password_reset'
PASSWORD_RESET_TIMEOUT_SECONDS = 600
PASSWORD_RESET_MAX_ATTEMPTS = 5
RESERVA_ESTADOS_ACTIVOS = ('Pendiente', 'Confirmada', 'Ocupada', '0', '1')
RESERVA_ESTADOS_SIN_CHECKIN = ('Pendiente', 'Confirmada', '0', '1')
RESERVA_ESTADOS_COMPLETADOS = ('Completada', 'Finalizada')


def _filtrar_reservas_checkout(queryset, busqueda):
    for termino in busqueda.split():
        queryset = queryset.filter(
            Q(codigo__icontains=termino) |
            Q(id_Huesped__nombres__icontains=termino) |
            Q(id_Huesped__apellidos__icontains=termino) |
            Q(id_Huesped__identificacion__icontains=termino)
        )
    return queryset


def _parse_reserva_checkout_id(valor):
    try:
        reserva_id = int(valor)
    except (TypeError, ValueError):
        return None
    return reserva_id if reserva_id > 0 else None


def _reservas_se_solapan(habitacion, fecha_inicio, fecha_salida, excluir_reserva_id=None):
    reservas_cruzadas = Reserva.objects.filter(
        id_Habitacion=habitacion,
        estado__in=RESERVA_ESTADOS_ACTIVOS,
        fecha_checkin__lt=fecha_salida,
        fecha_checkout__gt=fecha_inicio,
    )
    if excluir_reserva_id:
        reservas_cruzadas = reservas_cruzadas.exclude(id=excluir_reserva_id)
    return reservas_cruzadas.exists()


def _anotar_reservas_con_solapamiento(queryset):
    otras_reservas = Reserva.objects.filter(
        id_Habitacion_id=OuterRef('id_Habitacion_id'),
        estado__in=RESERVA_ESTADOS_ACTIVOS,
        fecha_checkin__lt=OuterRef('fecha_checkout'),
        fecha_checkout__gt=OuterRef('fecha_checkin'),
    ).exclude(id=OuterRef('id'))
    return queryset.annotate(tiene_solapamiento=Exists(otras_reservas))


def _habitacion_disponible_para_fechas(habitacion, fecha_in, fecha_out, excluir_reserva_id=None):
    fecha_inicio = fecha_in if isinstance(fecha_in, date) else parse_date(fecha_in or '')
    fecha_salida = fecha_out if isinstance(fecha_out, date) else parse_date(fecha_out or '')
    hoy = timezone.localdate()
    if not fecha_inicio or not fecha_salida or fecha_inicio < hoy or fecha_salida <= fecha_inicio:
        return False

    if not habitacion.estado:
        habitaciones_reservadas = _habitaciones_reservadas_hoy_ids(hoy)
        habitaciones_en_limpieza = _habitaciones_en_limpieza_ids(
            hoy,
            habitaciones_reservadas,
        )
        if habitacion.id in habitaciones_en_limpieza:
            return False

        if fecha_inicio <= hoy:
            reservas_actuales = Reserva.objects.filter(
                id_Habitacion=habitacion,
                estado__in=RESERVA_ESTADOS_ACTIVOS,
                fecha_checkin__lte=hoy,
                fecha_checkout__gte=hoy,
            )
            reserva_actual_excluida = False
            if excluir_reserva_id:
                reserva_actual_excluida = reservas_actuales.filter(
                    id=excluir_reserva_id
                ).exists()
                reservas_actuales = reservas_actuales.exclude(id=excluir_reserva_id)
            if reservas_actuales.exists():
                return False
            if not reserva_actual_excluida:
                return False

        if fecha_inicio > hoy:
            reservas_actuales_que_liberan_antes = Reserva.objects.filter(
                id_Habitacion=habitacion,
                estado__in=RESERVA_ESTADOS_ACTIVOS,
                fecha_checkin__lte=hoy,
                fecha_checkout__gte=hoy,
                fecha_checkout__lt=fecha_inicio,
            )
            if excluir_reserva_id:
                reservas_actuales_que_liberan_antes = reservas_actuales_que_liberan_antes.exclude(
                    id=excluir_reserva_id
                )
            if not reservas_actuales_que_liberan_antes.exists():
                return False

    return not _reservas_se_solapan(
        habitacion,
        fecha_inicio,
        fecha_salida,
        excluir_reserva_id,
    )


def _habitaciones_ocupadas_hoy_ids(hoy=None):
    hoy = hoy or timezone.localdate()
    reservas_con_checkin = Reserva.objects.filter(
        estado='Ocupada',
        fecha_checkin__lte=hoy,
    )
    return set(
        reservas_con_checkin.values_list('id_Habitacion_id', flat=True)
    )


def _habitaciones_reservadas_hoy_ids(hoy=None):
    hoy = hoy or timezone.localdate()
    reservas_en_curso = Reserva.objects.filter(
        estado__in=RESERVA_ESTADOS_ACTIVOS,
        fecha_checkin__lte=hoy,
        fecha_checkout__gte=hoy,
    )
    reservas_con_checkin_sin_checkout = Reserva.objects.filter(
        estado='Ocupada',
        fecha_checkin__lte=hoy,
    )
    return set(
        reservas_en_curso.values_list('id_Habitacion_id', flat=True)
    ) | set(
        reservas_con_checkin_sin_checkout.values_list('id_Habitacion_id', flat=True)
    )


def _habitaciones_en_limpieza_ids(hoy=None, habitaciones_ocupadas=None):
    hoy = hoy or timezone.localdate()
    if habitaciones_ocupadas is None:
        habitaciones_ocupadas = _habitaciones_reservadas_hoy_ids(hoy)

    habitaciones_no_disponibles = set(
        Habitacion.objects.filter(estado=False).values_list('id', flat=True)
    )
    habitaciones_con_checkout = set(Reserva.objects.filter(
        id_Habitacion_id__in=habitaciones_no_disponibles,
        estado__in=RESERVA_ESTADOS_COMPLETADOS,
        fecha_checkin__lte=hoy,
    ).values_list('id_Habitacion_id', flat=True))
    return habitaciones_con_checkout - habitaciones_ocupadas


def _sincronizar_habitacion_despues_reserva(habitacion_id, hoy=None):
    hoy = hoy or timezone.localdate()
    habitaciones_reservadas = _habitaciones_reservadas_hoy_ids(hoy)
    if habitacion_id in habitaciones_reservadas:
        Habitacion.objects.filter(id=habitacion_id).update(estado=False)
        return

    habitaciones_en_limpieza = _habitaciones_en_limpieza_ids(
        hoy,
        habitaciones_reservadas,
    )
    if habitacion_id in habitaciones_en_limpieza:
        Habitacion.objects.filter(id=habitacion_id).update(estado=False)
        return

    Habitacion.objects.filter(id=habitacion_id).update(estado=True)


def _cancelar_reservas_pendientes_vencidas():
    hoy = timezone.localdate()
    with transaction.atomic():
        Reserva.objects.filter(
            estado='Ocupada',
            fecha_checkin__gt=hoy,
        ).update(estado='Pendiente')

        reservas_sin_llegada = Reserva.objects.filter(
            estado__in=RESERVA_ESTADOS_SIN_CHECKIN,
            fecha_checkin__lt=hoy,
        )
        habitaciones_sin_llegada = set(
            reservas_sin_llegada.values_list('id_Habitacion_id', flat=True)
        )
        reservas_sin_llegada.update(estado='Cancelada')

        habitaciones_reservadas = _habitaciones_reservadas_hoy_ids(hoy)
        habitaciones_en_limpieza = _habitaciones_en_limpieza_ids(
            hoy,
            habitaciones_reservadas,
        )
        habitaciones_para_liberar = (
            habitaciones_sin_llegada - habitaciones_reservadas - habitaciones_en_limpieza
        )
        if habitaciones_reservadas:
            Habitacion.objects.filter(
                id__in=habitaciones_reservadas
            ).update(estado=False)

        habitaciones_futuras = set(
            Reserva.objects.filter(
                estado__in=RESERVA_ESTADOS_ACTIVOS,
                fecha_checkin__gt=hoy,
            ).values_list('id_Habitacion_id', flat=True)
        )
        habitaciones_futuras_para_disponibilizar = (
            habitaciones_futuras
            - habitaciones_reservadas
            - habitaciones_en_limpieza
        )
        habitaciones_para_disponibilizar = (
            habitaciones_para_liberar | habitaciones_futuras_para_disponibilizar
        )
        if habitaciones_para_disponibilizar:
            Habitacion.objects.filter(
                id__in=habitaciones_para_disponibilizar
            ).update(estado=True)


def home(request):
    return render(request, 'home.html')

def info_hotel(request):
    hotel = Hotel.objects.select_related('id_Municipio').first()
    context = {
        'hotel': hotel,
        'tipos_habitacion': Tipo_habitacion.objects.all().order_by('nombre'),
        'servicios': Servicios.objects.filter(estado=True).order_by('nombre'),
    }
    return render(request, 'nosotros.html', context)


def _admin_access_denied(request):
    usuario_id = request.session.get('usuario_id')
    if not usuario_id or not Usuario.objects.filter(
        id=usuario_id,
        estado=True,
        id_Rol__nombre__iexact='administrador',
    ).exists():
        return redirect('/login')
    return None


def _reception_access_denied(request):
    usuario_id = request.session.get('usuario_id')
    if not usuario_id:
        return redirect('/login')
    if Usuario.objects.filter(
        id=usuario_id,
        estado=True,
        id_Rol__nombre__iexact='recepcionista',
    ).exists():
        return None
    if Usuario.objects.filter(
        id=usuario_id,
        estado=True,
        id_Rol__nombre__iexact='administrador',
    ).exists():
        return redirect('/ahome')
    return redirect('/login')


def login(request):
    if request.method != "POST":
        return render(request, 'login.html')

    identificador = request.POST.get('txtUsername', '').strip()
    password = request.POST.get('txtPassword', '')
    recordar = request.POST.get('chkRecordar') == '1'

    if not identificador or not password:
        return render(request, 'login.html', {
            'error': 'Ingresa tu correo o nombre de usuario y contraseña.',
            'identificador': identificador,
            'recordar': recordar,
        })

    usuarios = list(
        Usuario.objects.filter(estado=True)
        .filter(
            Q(id_Rol__nombre__iexact='administrador') |
            Q(id_Rol__nombre__iexact='recepcionista')
        )
        .filter(
            Q(email__iexact=identificador) |
            Q(username__iexact=identificador)
        )
        .select_related('id_Rol')
        .order_by('id')[:2]
    )
    usuario = usuarios[0] if len(usuarios) == 1 else None

    if not usuario or not _verify_usuario_password(password, usuario.password):
        return render(request, 'login.html', {
            'error': 'Correo/usuario o contraseña incorrectos.',
            'identificador': identificador,
            'recordar': recordar,
        })

    request.session.pop(PASSWORD_RESET_SESSION_KEY, None)
    request.session.cycle_key()
    request.session['usuario_id'] = usuario.id
    request.session['usuario_nombre'] = usuario.nombres
    request.session['usuario_nombre_completo'] = f'{usuario.nombres} {usuario.apellidos}'.strip()
    request.session['rol_nombre'] = usuario.id_Rol.nombre
    request.session.set_expiry(14 * 24 * 60 * 60 if recordar else 0)

    rol = usuario.id_Rol.nombre.strip().casefold()
    if rol == 'administrador':
        return redirect('/ahome')
    if rol == 'recepcionista':
        return redirect('/rhome')

    request.session.flush()
    return render(request, 'login.html', {
        'error': 'La cuenta no tiene un rol habilitado para iniciar sesión.',
        'identificador': identificador,
        'recordar': recordar,
    })


def _verify_usuario_password(password, stored_password):
    try:
        identify_hasher(stored_password)
    except ValueError:
        return hmac.compare_digest(
            stored_password.encode('utf-8'),
            password.encode('utf-8'),
        )
    return check_password(password, stored_password)


def solicitar_recuperacion_password(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        request.session.pop(PASSWORD_RESET_SESSION_KEY, None)

        if not email:
            messages.error(request, 'Ingresa el correo asociado a tu cuenta.')
            return render(request, 'recuperar_password.html')

        usuarios = list(
            Usuario.objects.filter(email__iexact=email, estado=True)
            .filter(
                Q(id_Rol__nombre__iexact='administrador') |
                Q(id_Rol__nombre__iexact='recepcionista')
            )
            .order_by('id')[:2]
        )

        if len(usuarios) == 1:
            usuario = usuarios[0]
            codigo = f'{secrets.randbelow(1_000_000):06d}'
            try:
                enviados = send_mail(
                    'Código para restablecer tu contraseña',
                    (
                        f'Tu código de verificación es: {codigo}\n\n'
                        'El código vence en 10 minutos. Si no solicitaste este cambio, '
                        'puedes ignorar este mensaje.'
                    ),
                    None,
                    [usuario.email],
                    fail_silently=False,
                )
            except (OSError, smtplib.SMTPException):
                logger.exception('No se pudo enviar el código de recuperación.')
                messages.error(
                    request,
                    'No se pudo enviar el correo. Verifica la configuración de correo e inténtalo de nuevo.',
                )
                return redirect('password_reset_request')

            if enviados != 1:
                messages.error(
                    request,
                    'No se pudo enviar el correo. Verifica la configuración de correo e inténtalo de nuevo.',
                )
                return redirect('password_reset_request')

            request.session[PASSWORD_RESET_SESSION_KEY] = {
                'user_id': usuario.id,
                'email': usuario.email,
                'code_hash': make_password(codigo),
                'expires_at': int(time.time()) + PASSWORD_RESET_TIMEOUT_SECONDS,
                'attempts': 0,
            }

        messages.info(
            request,
            'Si el correo corresponde a una cuenta activa, recibirás un código de verificación.',
        )
        return redirect('password_reset_verify')

    return render(request, 'recuperar_password.html')


def verificar_codigo_recuperacion(request):
    estado = request.session.get(PASSWORD_RESET_SESSION_KEY)
    ahora = int(time.time())
    solicitud_valida = (
        isinstance(estado, dict) and
        isinstance(estado.get('expires_at'), int) and
        estado['expires_at'] > ahora and
        isinstance(estado.get('attempts'), int) and
        estado['attempts'] < PASSWORD_RESET_MAX_ATTEMPTS and
        bool(estado.get('code_hash'))
    )

    usuario = None
    if solicitud_valida:
        usuario = Usuario.objects.filter(
            id=estado.get('user_id'),
            email__iexact=estado.get('email', ''),
            estado=True,
        ).filter(
            Q(id_Rol__nombre__iexact='administrador') |
            Q(id_Rol__nombre__iexact='recepcionista')
        ).first()
        solicitud_valida = usuario is not None

    if not solicitud_valida:
        request.session.pop(PASSWORD_RESET_SESSION_KEY, None)
        if request.method == 'POST':
            messages.error(request, 'No se pudo validar el código. Solicita uno nuevo e inténtalo otra vez.')
        return render(request, 'restablecer_password.html')

    if request.method == 'POST':
        codigo = request.POST.get('codigo', '').strip()
        if not check_password(codigo, estado['code_hash']):
            estado['attempts'] += 1
            if estado['attempts'] >= PASSWORD_RESET_MAX_ATTEMPTS:
                request.session.pop(PASSWORD_RESET_SESSION_KEY, None)
                messages.error(
                    request,
                    'No se pudo validar el código. Solicita uno nuevo e inténtalo otra vez.',
                )
                return render(request, 'restablecer_password.html')

            request.session[PASSWORD_RESET_SESSION_KEY] = estado
            messages.error(request, 'No se pudo validar el código. Solicita uno nuevo e inténtalo otra vez.')
            return render(request, 'restablecer_password.html')

        nueva_password = request.POST.get('nueva_password', '')
        confirmar_password = request.POST.get('confirmar_password', '')
        if nueva_password != confirmar_password:
            messages.error(request, 'Las contraseñas no coinciden.')
            return render(request, 'restablecer_password.html')

        try:
            validate_password(nueva_password, user=usuario)
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
            return render(request, 'restablecer_password.html')

        usuario.password = make_password(nueva_password)
        usuario.save(update_fields=['password'])
        request.session.pop(PASSWORD_RESET_SESSION_KEY, None)
        messages.success(request, 'Tu contraseña se actualizó. Ya puedes iniciar sesión.')
        return redirect('/login')

    return render(request, 'restablecer_password.html')
    
def logout(request):
    auth_logout(request)
    return redirect('/login')

#region usuarios
def registrarusuario(request):
    mensaje = None

    if request.method == 'POST':
        id_rol = request.POST.get('id_Rol')
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '').strip()
        nombres = request.POST.get('nombres', '').strip()
        apellidos = request.POST.get('apellidos', '').strip()
        estado = request.POST.get('estado', '1') == '1'
        imagen = request.FILES.get('imagen')

        if id_rol and username and email and password and nombres and apellidos:
            if Usuario.objects.filter(username=username).exists():
                mensaje = f"El nombre de usuario '{username}' ya está registrado."
            else:
                Usuario.objects.create(
                    id_Rol_id=id_rol,
                    username=username,
                    email=email,
                    password=password,
                    nombres=nombres,
                    apellidos=apellidos,
                    estado=estado,
                    imagen=imagen,
                )
                return redirect('/rusuario')
        else:
            mensaje = "Por favor completa todos los campos obligatorios del usuario."

    query = request.GET.get('q', '').strip()
    queryset = Usuario.objects.select_related('id_Rol').order_by('-id')

    if query:
        queryset = queryset.filter(
            Q(nombres__icontains=query) |
            Q(apellidos__icontains=query) |
            Q(username__icontains=query) |
            Q(email__icontains=query)
        )

    context = {
        'usuarios': queryset,
        'roles': Rol.objects.all(),
        'query': query,
        'mensaje': mensaje,
        'total_usuarios': Usuario.objects.count(),
        'usuarios_activos': Usuario.objects.filter(estado=True).count(),
        'usuarios_inactivos': Usuario.objects.filter(estado=False).count(),
    }
    return render(request, 'usuarios/registrar.html', context)


def recepcion_home(request):
    denied = _reception_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    nombre_usuario = request.session.get('usuario_nombre', 'Recepcionista')
    return render(request, 'recepcion/Hrecep.html', {'nombre_usuario': nombre_usuario})

def actualizarusuario(request, idu):
    if not request.session.get('usuario_id'):
        return redirect('login')

    if request.method == "POST":
        id_Rol = request.POST.get('cboRol')
        usr  = request.POST.get('txtusr')
        ema = request.POST.get('txtEma')
        pasw = request.POST.get('txtPasw')
        nom = request.POST.get('txtNom')
        ape = request.POST.get('txtApe')
        est = request.POST.get('estado', '').strip()
        img = request.POST.get('txtImg')
        

        if id_Rol and usr and ema and pasw and nom and ape and est and img :
            usuario = Usuario.objects.get(id=idu)
            usuario.id_Rol = Rol.objects.get(id=id_Rol)
            usuario.username = usr
            usuario.email = ema
            usuario.password
            usuario.nombres = nom
            usuario.apellidos = ape
            usuario.estado = est
            usuario.imagen = img
            usuario.save()

            return redirect('/lusuarios')

    usuario = Usuario.objects.filter(id=idu).first()
    roles = Rol.objects.all()
    return render(request, 'usuarios/actualizar.html', {
        'usuario': usuario,
        'roles': roles,
    })


def eliminarusuario(request, idu):
    Usuario.objects.filter(id=idu).delete()
    return redirect('/lusuarios')
#endregion

#region huespedes
def registrarhuespedes(request):
    if request.method == "POST":
        tip = request.POST.get('cboTip')
        iden = request.POST.get('txtNum')
        nom = request.POST.get('txtNom')
        ape = request.POST.get('txtApe')
        ema = request.POST.get('txtEma')
        tel = request.POST.get('txtTel')
        nac = request.POST.get('txtNac')
        est = request.POST.get('estado', '').strip()
        
        if tip and iden and nom and ape and ema and tel and nac and est:
            if Huesped.objects.filter(identificacion=iden).exists():
                return render(request, 'recepcion/registrarhuesped.html', {
                    'error': f'El huésped con identificación {iden} ya existe'
                })
                
            try:
                huesped = Huesped()
                huesped.tipo = tip
                huesped.identificacion = iden
                huesped.nombres = nom
                huesped.apellidos = ape
                huesped.email = ema
                huesped.telefono = tel
                huesped.nacionalidad = nac
                huesped.estado = est
                huesped.save()

                return redirect("/lhuespedes")

            except IntegrityError:
                return render(request, 'recepcion/registrarhuesped.html', {
                    'error': f'El huésped con identificación {iden} ya está registrado.'
                })
                
    return render(request, 'huespedes/listarhuesped.html')

def listarhuespedes(request):
    if request.method == "POST":
        tip = request.POST.get('cboTip')
        iden = request.POST.get('txtNum')
        nom = request.POST.get('txtNom')
        ape = request.POST.get('txtApe')
        ema = request.POST.get('txtEma')
        tel = request.POST.get('txtTel')
        nac = request.POST.get('cboNac')
        est = request.POST.get('estado', '').strip()
        
        if tip and iden and nom and ape and ema and tel and nac:
            if not Huesped.objects.filter(identificacion=iden).exists():
                huesped = Huesped()
                huesped.tipo = tip
                huesped.identificacion = iden
                huesped.nombres = nom
                huesped.apellidos = ape
                huesped.email = ema
                huesped.telefono = tel
                huesped.nacionalidad = nac
                huesped.estado = est
                huesped.save()
        return redirect('/lhuespedes')

    huespedes = Huesped.objects.filter(estado=1)
    return render(request, 'huespedes/listahuesped.html', {'huespedes': huespedes})

def actualizar_huesped(request, id):
    try:
        huesped = Huesped.objects.get(id=id)
    except Huesped.DoesNotExist:
        return redirect('/lhuespedes')

    if request.method == 'POST':
        huesped.tipo = request.POST.get('cboTip')
        huesped.identificacion = request.POST.get('txtNum')
        huesped.nombres = request.POST.get('txtNom')
        huesped.apellidos = request.POST.get('txtApe')
        huesped.email = request.POST.get('txtEma')
        huesped.telefono = request.POST.get('txtTel')
        huesped.nacionalidad = request.POST.get('cboNac')
        huesped.estado = request.POST.get('estado','').strip()
        huesped.save()
        return redirect('/lhuespedes')

    context = {'huesped': huesped}
    return render(request, 'huespedes/actualizarhuesped.html', context)

def eliminar_huesped(request, id):
    try:
        huesped = Huesped.objects.get(id=id)
        huesped.estado = 0  
        huesped.save()
    except Huesped.DoesNotExist:
        pass
        
    return redirect('/lhuespedes')
#endregion

#region habitaciones
def registrarhabitacion(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    mensaje = None

    if request.method == 'POST':
        id_hotel = request.POST.get('id_Hotel')
        id_tipo = request.POST.get('id_Tipo_habitacion')
        numero = request.POST.get('numero', '').strip()
        precio = request.POST.get('precio') or '0.00'
        piso = request.POST.get('piso', '').strip()
        capacidad = request.POST.get('capacidad', '').strip()
        estado = request.POST.get('estado', '1') == '1'
        imagen = request.FILES.get('imagen')

        try:
            precio_decimal = Decimal(precio or '')
        except (InvalidOperation, TypeError, ValueError):
            precio_decimal = Decimal('-1')

        if id_hotel and id_tipo and numero and piso and capacidad:
            if Habitacion.objects.filter(numero__iexact=numero).exists():
                mensaje = f"La habitación #{numero} ya existe en la base de datos."
            elif not precio_decimal.is_finite() or precio_decimal < 0:
                mensaje = "El precio debe ser un valor válido mayor o igual a cero."
            elif not str(capacidad).isdigit() or int(capacidad) < 1:
                mensaje = "La capacidad debe ser un número entero mayor que cero."
            elif not Hotel.objects.filter(id=id_hotel).exists() or not Tipo_habitacion.objects.filter(id=id_tipo).exists():
                mensaje = "Selecciona un hotel y un tipo de habitación válidos."
            else:
                Habitacion.objects.create(
                    id_Hotel_id=id_hotel,
                    id_Tipo_habitacion_id=id_tipo,
                    numero=numero,
                    precio=precio_decimal,
                    piso=piso,
                    capacidad=capacidad,
                    estado=estado,
                    imagen=imagen,
                )
                return redirect('/ahabitaciones')
        else:
            mensaje = "Por favor completa todos los campos obligatorios de la habitación."

    query = request.GET.get('q', '').strip()
    queryset = Habitacion.objects.select_related(
        'id_Hotel',
        'id_Tipo_habitacion',
    ).order_by('id_Hotel__nombre', 'numero')

    if query:
        queryset = queryset.filter(
            Q(numero__icontains=query) |
            Q(piso__icontains=query) |
            Q(id_Hotel__nombre__icontains=query) |
            Q(id_Tipo_habitacion__nombre__icontains=query)
        )

    numeros_duplicados = Habitacion.objects.values('numero').annotate(
        cantidad=Count('id')
    ).filter(cantidad__gt=1).order_by('numero')
    total_habitaciones = Habitacion.objects.count()
    habitaciones_disponibles = Habitacion.objects.filter(estado=True).count()
    habitaciones_ocupadas = max(total_habitaciones - habitaciones_disponibles, 0)
    habitaciones_ocupadas_ids = _habitaciones_ocupadas_hoy_ids()
    habitaciones_reservadas_ids = _habitaciones_reservadas_hoy_ids()
    habitaciones_en_limpieza_ids = _habitaciones_en_limpieza_ids(
        habitaciones_ocupadas=habitaciones_reservadas_ids
    )

    context = {
        'habitaciones': queryset,
        'hoteles': Hotel.objects.all(),
        'tipos_habitacion': Tipo_habitacion.objects.all(),
        'query': query,
        'mensaje': mensaje,
        'numeros_duplicados': numeros_duplicados,
        'total_habitaciones': total_habitaciones,
        'habitaciones_disponibles': habitaciones_disponibles,
        'habitaciones_ocupadas': habitaciones_ocupadas,
        'habitaciones_ocupadas_ids': habitaciones_ocupadas_ids,
        'habitaciones_en_limpieza_ids': habitaciones_en_limpieza_ids,
    }
    return render(request, 'Administrador/habitaciones.html', context)

def listarhabitaciones(request):
    _cancelar_reservas_pendientes_vencidas()
    habitaciones = Habitacion.objects.select_related(
        'id_Hotel',
        'id_Tipo_habitacion',
    ).order_by('id_Hotel__nombre', 'numero')
    habitaciones_reservadas_ids = _habitaciones_reservadas_hoy_ids()
    habitaciones_en_limpieza_ids = _habitaciones_en_limpieza_ids(
        habitaciones_ocupadas=habitaciones_reservadas_ids
    )
    return render(request, 'habitacion/listar.html', {
        'habitaciones': habitaciones,
        'habitaciones_en_limpieza_ids': habitaciones_en_limpieza_ids,
        'hotel_contacto': Hotel.objects.filter(
            nombre__iexact='Hotel Sol de la Guajira'
        ).order_by('id').first(),
    })
#endregion

#region reservas
def crear_reserva(request):
    denied = _reception_access_denied(request)
    if denied:
        return denied
    _cancelar_reservas_pendientes_vencidas()
    hoy = timezone.localdate()

    habitaciones = Habitacion.objects.select_related('id_Hotel')
    huespedes = Huesped.objects.all()
    promociones = Promocion.objects.all()
    reservas = Reserva.objects.select_related(
        'id_Huesped',
        'id_Habitacion',
        'id_Habitacion__id_Hotel',
    )
    
    mensaje = None
    
    if request.method == 'POST':
        cod = request.POST.get('txtCod', '').strip()
        idhues = request.POST.get('cboHues')
        idhab = request.POST.get('cboHab')
        idprom = request.POST.get('id_Promocion')
        fecheckin = request.POST.get('txtFec_in')
        fecheckout = request.POST.get('txtFec_out')
        cantper = request.POST.get('cboCant')
        montot = request.POST.get('txtMontot')

        fecha_inicio = parse_date(fecheckin or '')
        fecha_salida = parse_date(fecheckout or '')
        if not all([cod, idhues, idhab, fecheckin, fecheckout, cantper, montot]):
            mensaje = "Completa todos los campos obligatorios de la reserva."
        elif Reserva.objects.filter(codigo__iexact=cod).exists():
            mensaje = f"El código de reserva '{cod}' ya está registrado."
        elif not fecha_inicio or not fecha_salida:
            mensaje = "Ingresa fechas válidas para la reserva."
        elif fecha_inicio < hoy or fecha_salida < hoy:
            mensaje = "Las fechas de check-in y check-out deben ser desde hoy en adelante."
        elif fecha_salida <= fecha_inicio:
            mensaje = "La salida (Check-out) debe ser posterior a la de entrada (Check-in)."
        else:
            habitacion = Habitacion.objects.filter(id=idhab).first()
            huesped = Huesped.objects.filter(id=idhues).first()
            try:
                cantidad_personas = int(cantper)
            except (TypeError, ValueError):
                cantidad_personas = 0

            if not habitacion or not huesped:
                mensaje = "Selecciona un huésped y una habitación válidos."
            elif cantidad_personas < 1:
                mensaje = "La cantidad de personas debe ser mayor que cero."
            elif cantidad_personas > int(habitacion.capacidad):
                mensaje = f"La cantidad de personas supera la capacidad máxima de la habitación ({habitacion.capacidad})."
            elif not _habitacion_disponible_para_fechas(habitacion, fecha_inicio, fecha_salida):
                mensaje = "La habitación no está disponible para las fechas seleccionadas."
            else:
                promocion = None
                if idprom:
                    promocion = Promocion.objects.filter(id=idprom).first()
                    if not promocion:
                        mensaje = "La promoción seleccionada no existe."

                if not mensaje:
                    Reserva.objects.create(
                        codigo=cod,
                        id_Huesped=huesped,
                        id_Habitacion=habitacion,
                        id_Promocion=promocion,
                        fecha_checkin=fecha_inicio,
                        fecha_checkout=fecha_salida,
                        cantidad_personas=cantidad_personas,
                        estado='Pendiente',
                        monto_total=montot,
                        fecha=hoy,
                    )
                    return redirect('/creservas')
                    
    context = {
        'habitaciones': habitaciones,
        'huespedes': huespedes,
        'promociones': promociones,
        'reservas': reservas,
        'mensaje': mensaje,
        'fecha_minima': hoy.isoformat(),
    }
    return render(request, 'reservas/crear.html', context)

def listar_reservas(request):
    denied = _reception_access_denied(request)
    if denied:
        return denied
    _cancelar_reservas_pendientes_vencidas()
    reservas = Reserva.objects.select_related(
        'id_Huesped',
        'id_Habitacion',
        'id_Habitacion__id_Hotel',
    )
    return render(request, 'reservas/crear.html', {
        'reservas': reservas,
        'fecha_minima': timezone.localdate().isoformat(),
    })

def modificar_reserva(request, pk):
    denied = _reception_access_denied(request)
    if denied:
        return denied
    _cancelar_reservas_pendientes_vencidas()
    try:
        reserva = Reserva.objects.get(id=pk)
    except Reserva.DoesNotExist:
        return redirect('/creservas')

    error = None
    hoy = timezone.localdate()
    if request.method == 'POST':
        codigo = request.POST.get('codigo', '').strip()
        huesped_id = request.POST.get('id_Huesped')
        habitacion_id = request.POST.get('id_Habitacion')
        fecha_registro = parse_date(request.POST.get('fecha', '') or '')
        fecha_inicio = parse_date(request.POST.get('fecha_checkin', '') or '')
        fecha_salida = parse_date(request.POST.get('fecha_checkout', '') or '')
        cantidad = request.POST.get('cantidad_personas', '').strip()
        promocion_id = request.POST.get('id_Promocion') or None
        monto_nuevo = request.POST.get('monto_total', '')
        try:
            cantidad_int = int(cantidad)
            monto = Decimal(monto_nuevo)
        except (InvalidOperation, TypeError, ValueError):
            cantidad_int, monto = 0, Decimal('-1')

        habitacion = Habitacion.objects.filter(id=habitacion_id).first()
        huesped = Huesped.objects.filter(id=huesped_id).first()
        estado_anterior = reserva.estado
        estado_enviado = request.POST.get('estado', '')
        estados_editables = ('Pendiente', 'Confirmada', 'Cancelada')
        estado_nuevo = (
            estado_anterior
            if estado_anterior in ('Ocupada', 'Completada')
            else estado_enviado if estado_enviado in estados_editables
            else 'Pendiente'
        )
        if estado_anterior == 'Ocupada' and fecha_inicio and fecha_inicio > hoy:
            estado_nuevo = 'Pendiente'

        if not all([codigo, huesped_id, habitacion_id, fecha_registro, fecha_inicio, fecha_salida]):
            error = "Completa todos los campos con datos válidos."
        elif fecha_inicio < hoy or fecha_salida < hoy:
            error = "Las fechas de check-in y check-out deben ser desde hoy en adelante."
        elif fecha_salida <= fecha_inicio:
            error = "La fecha de check-out debe ser posterior a la fecha de check-in."
        elif Reserva.objects.filter(codigo__iexact=codigo).exclude(id=reserva.id).exists():
            error = f"El código de reserva '{codigo}' ya está registrado."
        elif not habitacion or not huesped:
            error = "Selecciona un huésped y una habitación válidos."
        elif not str(habitacion.capacidad).isdigit() or cantidad_int < 1 or cantidad_int > int(habitacion.capacidad):
            error = "La cantidad de personas debe ser válida y no superar la capacidad de la habitación."
        elif not monto.is_finite() or monto < 0:
            error = "El monto total debe ser un valor válido mayor o igual a cero."
        elif promocion_id and not Promocion.objects.filter(id=promocion_id).exists():
            error = "La promoción seleccionada no existe."
        elif estado_nuevo != 'Cancelada' and _reservas_se_solapan(
            habitacion,
            fecha_inicio,
            fecha_salida,
            excluir_reserva_id=reserva.id,
        ):
            error = "La habitación ya tiene otra reserva en esas fechas."
        elif (
            habitacion.id != reserva.id_Habitacion_id
            and not _habitacion_disponible_para_fechas(
                habitacion,
                fecha_inicio,
                fecha_salida,
                excluir_reserva_id=reserva.id,
            )
        ):
            error = "La habitación no está disponible para esas fechas."

        if not error:
            habitacion_anterior_id = reserva.id_Habitacion_id
            reserva.codigo = codigo
            reserva.fecha = fecha_registro
            reserva.id_Huesped = huesped
            reserva.id_Habitacion = habitacion
            reserva.id_Promocion_id = promocion_id
            reserva.fecha_checkin = fecha_inicio
            reserva.fecha_checkout = fecha_salida
            reserva.cantidad_personas = str(cantidad_int)
            reserva.monto_total = monto
            reserva.estado = estado_nuevo
            reserva.save()
            if (
                habitacion_anterior_id != habitacion.id
                or estado_nuevo == 'Cancelada'
            ):
                _sincronizar_habitacion_despues_reserva(habitacion_anterior_id)
            _sincronizar_habitacion_despues_reserva(habitacion.id)
            _cancelar_reservas_pendientes_vencidas()
            return redirect('/creservas')

    context = {
        'reserva': reserva,
        'huespedes': Huesped.objects.all(),
        'habitaciones': Habitacion.objects.select_related('id_Hotel').filter(
            Q(estado=True) | Q(id=reserva.id_Habitacion_id)
        ),
        'promociones': Promocion.objects.all(),
        'error': error,
        'fecha_minima': hoy.isoformat(),
    }
    return render(request, 'reservas/modificar.html', context)

def cancelar_reserva(request, pk):
    denied = _reception_access_denied(request)
    if denied:
        return denied
    _cancelar_reservas_pendientes_vencidas()
    try:
        reserva = Reserva.objects.get(id=pk)
        if reserva.estado not in RESERVA_ESTADOS_SIN_CHECKIN:
            messages.error(request, "Solo se pueden cancelar reservas pendientes o confirmadas.")
        else:
            habitacion_id = reserva.id_Habitacion_id
            reserva.estado = 'Cancelada'
            reserva.save(update_fields=['estado'])
            _sincronizar_habitacion_despues_reserva(habitacion_id)
    except Reserva.DoesNotExist:
        pass
    return redirect('/creservas')

def consultar_disponibilidad(request):
    denied = _reception_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    tipos = Tipo_habitacion.objects.all()
    habitaciones_disponibles = None
    mensaje = None

    # Capturamos los filtros enviados por GET
    fecha_in = request.GET.get('txtFec_in')
    fecha_out = request.GET.get('txtFec_out')
    tipo_id = request.GET.get('cboTip')
    capacidad = request.GET.get('txtCap')

    if fecha_in and fecha_out:
        fecha_inicio = parse_date(fecha_in)
        fecha_salida = parse_date(fecha_out)
        if not fecha_inicio or not fecha_salida:
            mensaje = "Ingresa fechas válidas para consultar la disponibilidad."
        elif fecha_inicio < timezone.localdate():
            mensaje = "La fecha de check-in no puede estar en el pasado."
        elif fecha_inicio >= fecha_salida:
            mensaje = "La fecha de salida (Check-out) debe ser posterior a la de entrada (Check-in)."
        else:
            habitaciones_candidatas = Habitacion.objects.filter(
                estado=True
            ).select_related('id_Hotel', 'id_Tipo_habitacion')
            if fecha_inicio > timezone.localdate():
                habitaciones_que_se_liberan = Reserva.objects.filter(
                    estado__in=RESERVA_ESTADOS_ACTIVOS,
                    fecha_checkin__lte=timezone.localdate(),
                    fecha_checkout__gte=timezone.localdate(),
                    fecha_checkout__lt=fecha_inicio,
                ).values_list('id_Habitacion_id', flat=True)
                habitaciones_candidatas = Habitacion.objects.filter(
                    Q(estado=True) | Q(id__in=habitaciones_que_se_liberan)
                ).select_related('id_Hotel', 'id_Tipo_habitacion')

            reservas_cruzadas = Reserva.objects.filter(
                estado__in=RESERVA_ESTADOS_ACTIVOS,
                fecha_checkin__lt=fecha_salida,
                fecha_checkout__gt=fecha_inicio,
            ).values_list('id_Habitacion_id', flat=True)

            habitaciones_disponibles = habitaciones_candidatas.exclude(
                id__in=reservas_cruzadas
            )

            if tipo_id:
                habitaciones_disponibles = habitaciones_disponibles.filter(id_Tipo_habitacion_id=tipo_id)
            if capacidad:
                if capacidad.isdigit():
                    habitaciones_disponibles = habitaciones_disponibles.filter(capacidad__gte=int(capacidad))
                else:
                    habitaciones_disponibles = None
                    mensaje = "La capacidad debe ser un número entero válido."
            if habitaciones_disponibles is not None:
                habitaciones_disponibles = habitaciones_disponibles.select_related(
                    'id_Hotel',
                    'id_Tipo_habitacion',
                )

    context = {
        'tipos': tipos,
        'habitaciones': habitaciones_disponibles,
        'fecha_in': fecha_in,
        'fecha_out': fecha_out,
        'tipo_seleccionado': tipo_id,
        'capacidad': capacidad,
        'mensaje': mensaje
    }
    return render(request, 'reservas/disponibilidad.html', context)

def registrar_checkin(request):
    denied = _reception_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    mensaje = None
    error = None
    hoy = timezone.localdate()

    if request.method == 'POST':
        reserva_id = request.POST.get('reserva_id')

        if reserva_id:
            try:
                reserva = Reserva.objects.get(id=reserva_id)
                if (
                    reserva.estado in RESERVA_ESTADOS_SIN_CHECKIN
                    and reserva.fecha_checkin <= hoy <= reserva.fecha_checkout
                ):
                    reserva.estado = 'Ocupada'
                    reserva.save(update_fields=['estado'])
                    habitacion = reserva.id_Habitacion
                    habitacion.estado = False
                    habitacion.save(update_fields=['estado'])

                    mensaje = f"Check-in registrado exitosamente para la reserva {reserva.codigo} (Habitación {habitacion.numero})."
                else:
                    error = (
                        f"La reserva {reserva.codigo} no está disponible para check-in. "
                        "El check-in solo se puede registrar desde la fecha de llegada "
                        "hasta la fecha de salida."
                    )
            except Reserva.DoesNotExist:
                error = "No se encontró la reserva seleccionada."

    busqueda = request.GET.get('q', '').strip()
    reservas_pendientes = Reserva.objects.filter(
        estado__in=RESERVA_ESTADOS_SIN_CHECKIN,
        fecha_checkin__lte=hoy,
        fecha_checkout__gte=hoy,
    ).select_related(
        'id_Huesped',
        'id_Habitacion',
        'id_Habitacion__id_Hotel',
        'id_Habitacion__id_Tipo_habitacion',
    )

    if busqueda:
        reservas_pendientes = reservas_pendientes.filter(
            Q(codigo__icontains=busqueda) |
            Q(id_Huesped__identificacion__icontains=busqueda) |
            Q(id_Huesped__nombres__icontains=busqueda) |
            Q(id_Huesped__apellidos__icontains=busqueda)
        )

    reservas_programadas_hoy = reservas_pendientes.filter(
        fecha_checkin=hoy,
    )

    hospedados_actuales = Reserva.objects.filter(
        estado='Ocupada',
        fecha_checkin__lte=hoy,
        fecha_checkout__gte=hoy,
    ).select_related('id_Huesped', 'id_Habitacion')

    context = {
        'reservas': reservas_pendientes,
        'reservas_pendientes': reservas_pendientes,
        'reservas_programadas_hoy': reservas_programadas_hoy,
        'hospedados_actuales': hospedados_actuales,
        'busqueda': busqueda,
        'mensaje': mensaje,
        'error': error,
    }
    return render(request, 'recepcion/checkin.html', context)

def registrar_checkout(request, pk=None):
    denied = _reception_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    hoy = timezone.localdate()
    reservas_aptas = Reserva.objects.filter(
        estado='Ocupada',
        fecha_checkin__lte=hoy,
    )
    busqueda = (
        request.POST.get('busqueda', '').strip()
        if request.method == 'POST'
        else request.GET.get('busqueda', '').strip()
    )
    reservas_checkout = _filtrar_reservas_checkout(
        reservas_aptas,
        busqueda,
    ).select_related(
        'id_Huesped',
        'id_Habitacion',
        'id_Habitacion__id_Tipo_habitacion',
    ).order_by('fecha_checkout', 'id')

    accion = request.GET.get('accion', '')
    reserva_id_original = (
        request.POST.get('reserva_id')
        if request.method == 'POST'
        else pk or request.GET.get('reserva_id')
    )
    reserva_id = _parse_reserva_checkout_id(reserva_id_original)
    reserva = None
    mensaje = None
    error = None
    if request.method == 'POST':
        if not reserva_id:
            error = "Selecciona una reserva válida para confirmar el check-out."
        else:
            reserva = reservas_aptas.filter(id=reserva_id).first()
            if not reserva:
                error = "La reserva seleccionada ya no está disponible para check-out."
    elif accion == 'buscar' or (busqueda and not accion and not reserva_id):
        if not busqueda:
            error = "Escribe el código de reserva, nombre, apellido o identificación del huésped."
        else:
            cantidad_coincidencias = reservas_checkout.count()
            if cantidad_coincidencias == 1:
                reserva = reservas_checkout.first()
            elif cantidad_coincidencias > 1:
                mensaje = "Se encontraron varias reservas. Selecciona una en la lista y pulsa Cargar Reserva."
            else:
                error = "No se encontraron reservas ocupadas que coincidan con la búsqueda."
    elif accion == 'seleccionar' or reserva_id_original:
        if not reserva_id:
            error = "Selecciona una reserva válida de la lista."
        else:
            reserva = reservas_checkout.filter(id=reserva_id).first()
            if not reserva:
                error = "La reserva seleccionada ya no está disponible para check-out."

    consumos = []
    total_pagar = Decimal('0.00')
    noches = 0
    resumen_error = None
    if reserva:
        consumos, total_pagar, noches, resumen_error = _checkout_consumos(reserva)
        if resumen_error:
            error = resumen_error

    if request.method == 'POST' and reserva and not resumen_error:
        with transaction.atomic():
            reserva_bloqueada = Reserva.objects.select_for_update().filter(
                id=reserva.id,
                estado='Ocupada',
                fecha_checkin__lte=hoy,
            ).first()
            if not reserva_bloqueada:
                error = "La reserva ya no está disponible para check-out."
            else:
                habitacion = Habitacion.objects.select_for_update().get(
                    id=reserva_bloqueada.id_Habitacion_id,
                )
                reserva_bloqueada.estado = 'Completada'
                reserva_bloqueada.save(update_fields=['estado'])
                habitacion.estado = False
                habitacion.save(update_fields=['estado'])

        if not error:
            return redirect('/creservas')

    if reserva:
        mensaje = mensaje or None
    hora_llegada = timezone.localtime(
        timezone.now(),
        ZoneInfo('America/Bogota'),
    ).strftime('%I:%M %p').lstrip('0')
    context = {
        'reserva': reserva,
        'reservas_checkout': reservas_checkout,
        'hay_reservas_aptas': reservas_aptas.exists(),
        'busqueda': busqueda,
        'noches': noches,
        'consumos': consumos,
        'total_pagar': total_pagar,
        'hora_llegada': hora_llegada,
        'mensaje': mensaje,
        'error': error,
    }
    return render(request, 'recepcion/checkout.html', context)


def registrar_pagos(request, pk=None):
    denied = _reception_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    reservas = Reserva.objects.select_related(
        'id_Huesped',
        'id_Habitacion',
        'id_Habitacion__id_Hotel',
        'id_Habitacion__id_Tipo_habitacion',
    ).order_by('-id')

    reserva = None
    reserva_id = pk or request.GET.get('reserva_id') or request.POST.get('reserva_id')
    if reserva_id:
        reserva = reservas.filter(id=reserva_id).first()

    mensaje = None
    error = None
    if request.method == 'POST':
        monto_pago = request.POST.get('txtMontoPago')
        metodo_pago = request.POST.get('cboMetodoPago')

        if reserva and monto_pago:
            mensaje = f"Pago de $ {monto_pago} registrado para la reserva {reserva.codigo} ({metodo_pago})."
        else:
            error = "Selecciona una reserva válida e ingresa el monto a pagar."

    total_estadia = reserva.monto_total if reserva else 0

    context = {
        'reservas': reservas,
        'reserva': reserva,
        'total_estadia': total_estadia,
        'saldo_pendiente': 0,
        'fecha_hoy': datetime.now().date(),
        'mensaje': mensaje,
        'error': error,
    }
    return render(request, 'recepcion/pagos.html', context)


#endregion

#region servicios

def registrar_servicio_adicional(request):
    mensaje = None

    if request.method == "POST":
        nombre = request.POST.get('txtNombre', '').strip()
        descripcion = request.POST.get('txtDescripcion', '').strip()
        precio = request.POST.get('txtPrecio')
        estado_str = request.POST.get('cboEstado', 'True')
        estado_bool = estado_str == 'True'

        if nombre and descripcion and precio:
            Servicios.objects.create(
                nombre=nombre,
                descripcion=descripcion,
                precio=precio,
                estado=estado_bool
            )
            return redirect('/rservicio')
        else:
            mensaje = "Por favor completa el nombre, la descripción y el precio del servicio."

    servicios = Servicios.objects.all()
    return render(request, 'servicios/rservicios.html', {
        'servicios': servicios,
        'mensaje': mensaje
    })

def listarservicios(request):
    servicios = Servicios.objects.all()
    return render(request, 'servicios/listars.html', {'servicios': servicios})
#endregion

#region administración
def admin_home(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    today = timezone.localdate()
    nombre_usuario = request.session.get('usuario_nombre', 'Administrador')
    total_habitaciones = Habitacion.objects.count()
    hab_disponibles = Habitacion.objects.filter(estado=True).count()
    reservas_estancia_actual = Reserva.objects.filter(
        estado='Ocupada',
        fecha_checkin__lte=today,
    )
    habitaciones_ocupadas = reservas_estancia_actual.values('id_Habitacion_id').distinct().count()
    huespedes_alojados = reservas_estancia_actual.values('id_Huesped_id').distinct().count()
    porcentaje_ocupacion = round(habitaciones_ocupadas * 100 / total_habitaciones, 2) if total_habitaciones else 0
    reservas_activas = Reserva.objects.filter(
        estado__in=RESERVA_ESTADOS_ACTIVOS
    ).count()

    ingresos_mes = Pago.objects.filter(
        fecha__year=today.year,
        fecha__month=today.month,
    ).aggregate(total=Sum('monto'))['total'] or 0

    total_servicios = ExpressionWrapper(
        F('precio') * Cast('cantidad', output_field=DecimalField(max_digits=10, decimal_places=2)),
        output_field=DecimalField(max_digits=20, decimal_places=2),
    )
    servicios_vendidos = Servicio_reserva.objects.filter(
        fecha__year=today.year,
        fecha__month=today.month,
    ).aggregate(total=Sum(total_servicios))['total'] or 0

    return render(request, 'Administrador/Hadmin.html', {
        'nombre_usuario': nombre_usuario,
        'fecha_actual': today,
        'porcentaje_ocupacion': porcentaje_ocupacion,
        'reservas_activas': reservas_activas,
        'ingresos_mes': ingresos_mes,
        'hab_disponibles': hab_disponibles,
        'total_habitaciones': total_habitaciones,
        'huespedes_alojados': huespedes_alojados,
        'servicios_vendidos': servicios_vendidos,
    })

def indicadores(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    total_habitaciones = Habitacion.objects.count()
    habitaciones_disponibles = Habitacion.objects.filter(estado=True).count()
    habitaciones_ocupadas = max(total_habitaciones - habitaciones_disponibles, 0)

    tasa_ocupacion = round((habitaciones_ocupadas / total_habitaciones) * 100) if total_habitaciones > 0 else 0

    total_reservas = Reserva.objects.count()
    reservas_confirmadas = Reserva.objects.filter(estado__in=['Confirmada', 'Ocupada', '1']).count()
    reservas_pendientes = Reserva.objects.filter(estado__in=['Pendiente', '0']).count()
    reservas_ocupadas_finalizadas = Reserva.objects.filter(estado='Completada').count()
    reservas_canceladas = Reserva.objects.filter(estado='Cancelada').count()

    ingresos_totales = Reserva.objects.exclude(estado='Cancelada').aggregate(total=Sum('monto_total'))['total'] or 0
    tarifa_promedio = Reserva.objects.exclude(estado='Cancelada').aggregate(prom=Avg('monto_total'))['prom'] or 0
    if not tarifa_promedio and total_habitaciones > 0:
        tarifa_promedio = Habitacion.objects.aggregate(prom=Avg('precio'))['prom'] or 0

    total_huespedes = Huesped.objects.count()
    total_servicios = Servicios.objects.count()
    servicios_activos = Servicios.objects.filter(estado=True).count()

    context = {
        'total_habitaciones': total_habitaciones,
        'habitaciones_disponibles': habitaciones_disponibles,
        'habitaciones_ocupadas': habitaciones_ocupadas,
        'tasa_ocupacion': tasa_ocupacion,
        'ingresos_totales': ingresos_totales,
        'tarifa_promedio': round(tarifa_promedio, 2) if tarifa_promedio else 0,
        'total_reservas': total_reservas,
        'reservas_confirmadas': reservas_confirmadas,
        'reservas_pendientes': reservas_pendientes,
        'reservas_ocupadas_finalizadas': reservas_ocupadas_finalizadas,
        'reservas_canceladas': reservas_canceladas,
        'total_huespedes': total_huespedes,
        'total_servicios': total_servicios,
        'servicios_activos': servicios_activos,
    }
    return render(request, 'Administrador/indicadores.html', context)

def reportes(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    estado = request.GET.get('estado', '').strip()
    fecha_inicio = request.GET.get('fecha_inicio', '').strip()
    fecha_fin = request.GET.get('fecha_fin', '').strip()

    queryset = _anotar_reservas_con_solapamiento(
        Reserva.objects.select_related(
            'id_Huesped',
            'id_Habitacion',
            'id_Habitacion__id_Hotel',
        )
    ).order_by('-id')

    if estado:
        queryset = queryset.filter(estado=estado)
    if fecha_inicio:
        queryset = queryset.filter(fecha_checkin__gte=fecha_inicio)
    if fecha_fin:
        queryset = queryset.filter(fecha_checkout__lte=fecha_fin)

    cantidad_reporte = queryset.count()
    monto_reporte = queryset.exclude(estado='Cancelada').aggregate(total=Sum('monto_total'))['total'] or 0
    personas_reporte = sum(
        int(cantidad) for cantidad in queryset.exclude(estado='Cancelada')
        .values_list('cantidad_personas', flat=True)
        if str(cantidad).isdigit()
    )

    context = {
        'reservas_reporte': queryset,
        'estado_filtro': estado,
        'fecha_inicio': fecha_inicio,
        'fecha_fin': fecha_fin,
        'cantidad_reporte': cantidad_reporte,
        'monto_reporte': monto_reporte,
        'personas_reporte': personas_reporte,
    }
    return render(request, 'Administrador/reportes.html', context)

def admin_reservas(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    mensaje = None
    hoy = timezone.localdate()

    if request.method == 'POST':
        codigo = request.POST.get('txtCod', '').strip()
        huesped_id = request.POST.get('cboHues')
        habitacion_id = request.POST.get('cboHab')
        fecha_in = request.POST.get('txtFec_in')
        fecha_out = request.POST.get('txtFec_out')
        cantidad = request.POST.get('cboCant')
        promocion_id = request.POST.get('id_Promocion') or None
        monto_total = request.POST.get('txtMontot')

        try:
            cantidad_int = int(cantidad or 0)
            monto_decimal = Decimal(monto_total or '')
        except (InvalidOperation, TypeError, ValueError):
            cantidad_int = 0
            monto_decimal = Decimal('0')
        fecha_inicio = parse_date(fecha_in or '')
        fecha_salida = parse_date(fecha_out or '')

        if codigo and huesped_id and habitacion_id and fecha_in and fecha_out and cantidad and monto_total:
            if Reserva.objects.filter(codigo__iexact=codigo).exists():
                mensaje = f"El código de reserva '{codigo}' ya existe."
            elif not fecha_inicio or not fecha_salida:
                mensaje = "Ingresa fechas válidas para la reserva."
            elif fecha_inicio < hoy or fecha_salida < hoy:
                mensaje = "Las fechas de check-in y check-out deben ser desde hoy en adelante."
            elif fecha_inicio >= fecha_salida:
                mensaje = "La fecha de salida debe ser posterior a la fecha de entrada."
            elif cantidad_int < 1:
                mensaje = "La cantidad de personas debe ser mayor que cero."
            elif not monto_decimal.is_finite() or monto_decimal < 0:
                mensaje = "El monto total no puede ser negativo."
            else:
                habitacion = Habitacion.objects.filter(id=habitacion_id).first()
                huesped = Huesped.objects.filter(id=huesped_id, estado=True).first()
                if not habitacion or not huesped:
                    mensaje = "Selecciona un huésped activo y una habitación válida."
                elif not str(habitacion.capacidad).isdigit() or cantidad_int > int(habitacion.capacidad):
                    mensaje = "La cantidad de personas supera la capacidad de la habitación."
                elif not _habitacion_disponible_para_fechas(habitacion, fecha_inicio, fecha_salida):
                    mensaje = "La habitación no está disponible para esas fechas."
                elif promocion_id and not Promocion.objects.filter(id=promocion_id).exists():
                    mensaje = "La promoción seleccionada no existe."
                else:
                    Reserva.objects.create(
                        codigo=codigo,
                        id_Huesped=huesped,
                        id_Habitacion=habitacion,
                        fecha=hoy,
                        fecha_checkin=fecha_inicio,
                        fecha_checkout=fecha_salida,
                        cantidad_personas=str(cantidad_int),
                        id_Promocion_id=promocion_id,
                        monto_total=monto_decimal,
                        estado='Pendiente',
                    )
                    return redirect('/areservas')
        else:
            mensaje = "Por favor completa todos los campos obligatorios de la reserva."

    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()

    queryset = _anotar_reservas_con_solapamiento(
        Reserva.objects.select_related(
            'id_Huesped',
            'id_Habitacion',
            'id_Habitacion__id_Hotel',
        )
    ).order_by('-id')

    if query:
        queryset = queryset.filter(
            Q(codigo__icontains=query) |
            Q(id_Huesped__nombres__icontains=query) |
            Q(id_Huesped__apellidos__icontains=query) |
            Q(id_Huesped__identificacion__icontains=query) |
            Q(id_Habitacion__numero__icontains=query)
        )

    if estado:
        queryset = queryset.filter(estado=estado)

    context = {
        'reservas': queryset,
        'huespedes': Huesped.objects.filter(estado=True),
        'huespedes_todos': Huesped.objects.all(),
        'habitaciones': Habitacion.objects.select_related('id_Hotel').all(),
        'habitaciones_todas': Habitacion.objects.select_related('id_Hotel').all(),
        'promociones': Promocion.objects.all(),
        'mensaje': mensaje,
        'query': query,
        'estado_filtro': estado,
        'fecha_minima': hoy.isoformat(),
        'total_reservas': Reserva.objects.count(),
        'reservas_activas': Reserva.objects.filter(estado__in=['Confirmada', 'Ocupada', '1']).count(),
        'reservas_pendientes': Reserva.objects.filter(estado__in=['Pendiente', '0']).count(),
        'reservas_canceladas': Reserva.objects.filter(estado='Cancelada').count(),
    }
    return render(request, 'Administrador/reservas.html', context)

def _checkout_consumos(reserva):
    noches = max((reserva.fecha_checkout - reserva.fecha_checkin).days, 1)
    total_estadia = reserva.monto_total
    consumos = [{
        'concepto': 'Alojamiento',
        'cantidad': noches,
        'valor_unitario': (total_estadia / Decimal(noches)).quantize(Decimal('0.01')),
        'total': total_estadia,
        'icono': 'fa-bed',
    }]
    total_pagar = total_estadia

    servicios_reserva = Servicio_reserva.objects.filter(
        id_Reserva=reserva,
    ).select_related('id_Servicio').order_by('id')

    for servicio_reserva in servicios_reserva:
        try:
            cantidad = Decimal(servicio_reserva.cantidad)
        except (InvalidOperation, TypeError, ValueError):
            logger.error(
                "Cantidad inválida en Servicio_reserva id=%s durante el check-out de Reserva id=%s.",
                servicio_reserva.id,
                reserva.id,
            )
            return consumos, None, noches, (
                "No se puede calcular el consumo de un servicio porque su cantidad no es válida. "
                "Verifica el registro del servicio antes de confirmar el check-out."
            )

        if not cantidad.is_finite() or cantidad <= 0:
            logger.error(
                "Cantidad no positiva en Servicio_reserva id=%s durante el check-out de Reserva id=%s.",
                servicio_reserva.id,
                reserva.id,
            )
            return consumos, None, noches, (
                "No se puede calcular el consumo de un servicio porque su cantidad no es válida. "
                "Verifica el registro del servicio antes de confirmar el check-out."
            )

        total_servicio = (servicio_reserva.precio * cantidad).quantize(Decimal('0.01'))
        consumos.append({
            'concepto': servicio_reserva.id_Servicio.nombre,
            'cantidad': cantidad,
            'valor_unitario': servicio_reserva.precio,
            'total': total_servicio,
            'icono': 'fa-concierge-bell',
        })
        total_pagar += total_servicio

    return consumos, total_pagar, noches, None


def ingresos(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    metodo = request.GET.get('metodo', '').strip()
    fecha_inicio = request.GET.get('fecha_inicio', '').strip()
    fecha_fin = request.GET.get('fecha_fin', '').strip()

    queryset = Pago.objects.select_related(
        'id_Reserva__id_Huesped', 'id_Usuario'
    ).order_by('-fecha', '-id')

    if metodo:
        queryset = queryset.filter(metodo=metodo)
    if fecha_inicio:
        queryset = queryset.filter(fecha__gte=fecha_inicio)
    if fecha_fin:
        queryset = queryset.filter(fecha__lte=fecha_fin)

    ingresos_totales = Pago.objects.aggregate(total=Sum('monto'))['total'] or 0
    ingresos_filtrados = queryset.aggregate(total=Sum('monto'))['total'] or 0
    cantidad_pagos = queryset.count()

    context = {
        'pagos': queryset,
        'metodo_filtro': metodo,
        'fecha_inicio': fecha_inicio,
        'fecha_fin': fecha_fin,
        'ingresos_totales': ingresos_totales,
        'ingresos_filtrados': ingresos_filtrados,
        'cantidad_pagos': cantidad_pagos,
    }
    return render(request, 'Administrador/ingresos.html', context)

def ocupacion(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    estado_filtro = request.GET.get('estado', '').strip().lower()

    todas_habitaciones = Habitacion.objects.select_related(
        'id_Hotel',
        'id_Tipo_habitacion',
    )
    total_habitaciones = todas_habitaciones.count()
    habitaciones_disponibles = todas_habitaciones.filter(estado=True).count()
    habitaciones_ocupadas_ids = _habitaciones_ocupadas_hoy_ids()
    habitaciones_reservadas_ids = _habitaciones_reservadas_hoy_ids()
    habitaciones_en_limpieza_ids = _habitaciones_en_limpieza_ids(
        habitaciones_ocupadas=habitaciones_reservadas_ids
    )
    habitaciones_en_limpieza = len(habitaciones_en_limpieza_ids)
    habitaciones_ocupadas = len(habitaciones_ocupadas_ids)
    porcentaje_ocupacion = round((habitaciones_ocupadas / total_habitaciones) * 100) if total_habitaciones > 0 else 0
    capacidad_total = sum(
        int(capacidad) for capacidad in todas_habitaciones.values_list('capacidad', flat=True)
        if str(capacidad).isdigit()
    )

    queryset = todas_habitaciones.order_by('id_Hotel__nombre', 'numero')
    if estado_filtro == 'disponible':
        queryset = queryset.filter(estado=True)
    elif estado_filtro == 'ocupada':
        queryset = queryset.filter(estado=False)

    context = {
        'habitaciones': queryset,
        'estado_filtro': estado_filtro,
        'total_habitaciones': total_habitaciones,
        'habitaciones_disponibles': habitaciones_disponibles,
        'habitaciones_ocupadas': habitaciones_ocupadas,
        'habitaciones_ocupadas_ids': habitaciones_ocupadas_ids,
        'habitaciones_en_limpieza_ids': habitaciones_en_limpieza_ids,
        'habitaciones_en_limpieza': habitaciones_en_limpieza,
        'porcentaje_ocupacion': porcentaje_ocupacion,
        'capacidad_total': capacidad_total,
    }
    return render(request, 'Administrador/ocupacion.html', context)

def estadisticas(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    total_reservas = Reserva.objects.count()
    reservas_activas = Reserva.objects.filter(estado__in=['Confirmada', 'Ocupada', '1']).count()
    reservas_pendientes = Reserva.objects.filter(estado__in=['Pendiente', '0']).count()
    reservas_canceladas = Reserva.objects.filter(estado='Cancelada').count()

    pct_activas = round((reservas_activas / total_reservas) * 100) if total_reservas > 0 else 0
    pct_pendientes = round((reservas_pendientes / total_reservas) * 100) if total_reservas > 0 else 0
    tasa_cancelacion = round((reservas_canceladas / total_reservas) * 100) if total_reservas > 0 else 0

    ingreso_promedio = Reserva.objects.exclude(estado='Cancelada').aggregate(prom=Avg('monto_total'))['prom'] or 0
    total_huespedes = Huesped.objects.count()

    total_habitaciones = Habitacion.objects.count()
    estadisticas_tipos = []
    for tipo in Tipo_habitacion.objects.all():
        cantidad = Habitacion.objects.filter(id_Tipo_habitacion=tipo).count()
        porcentaje = round((cantidad / total_habitaciones) * 100) if total_habitaciones > 0 else 0
        estadisticas_tipos.append({
            'nombre': tipo.nombre,
            'cantidad': cantidad,
            'porcentaje': porcentaje,
        })

    context = {
        'total_reservas': total_reservas,
        'reservas_activas': reservas_activas,
        'reservas_pendientes': reservas_pendientes,
        'reservas_canceladas': reservas_canceladas,
        'pct_activas': pct_activas,
        'pct_pendientes': pct_pendientes,
        'tasa_cancelacion': tasa_cancelacion,
        'ingreso_promedio': round(ingreso_promedio, 2) if ingreso_promedio else 0,
        'total_huespedes': total_huespedes,
        'estadisticas_tipos': estadisticas_tipos,
    }
    return render(request, 'Administrador/estadisticas.html', context)

def tipohab(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    mensaje = None

    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        descripcion = request.POST.get('descripcion', '').strip()

        if nombre and descripcion:
            if Tipo_habitacion.objects.filter(nombre__iexact=nombre).exists():
                mensaje = f"Ya existe un tipo de habitación llamado '{nombre}'."
            else:
                Tipo_habitacion.objects.create(
                    nombre=nombre,
                    descripcion=descripcion,
                )
                return redirect('/atipohab')
        else:
            mensaje = "Por favor completa el nombre y la descripción del tipo de habitación."

    query = request.GET.get('q', '').strip()
    queryset = Tipo_habitacion.objects.annotate(
        total_habitaciones=Count('habitacion')
    ).order_by('nombre')

    if query:
        queryset = queryset.filter(
            Q(nombre__icontains=query) |
            Q(descripcion__icontains=query)
        )

    context = {
        'tipos': queryset,
        'query': query,
        'mensaje': mensaje,
        'total_tipos': Tipo_habitacion.objects.count(),
        'total_habitaciones': Habitacion.objects.count(),
    }
    return render(request, 'Administrador/tipohab.html', context)

def admin_servicios(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    mensaje = None

    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        descripcion = request.POST.get('descripcion', '').strip()
        try:
            precio = Decimal(request.POST.get('precio') or '')
        except (InvalidOperation, TypeError, ValueError):
            precio = Decimal('-1')
        estado = request.POST.get('estado', '1') == '1'

        if nombre and descripcion and precio.is_finite() and precio >= 0:
            if Servicios.objects.filter(nombre__iexact=nombre).exists():
                mensaje = f"Ya existe un servicio registrado con el nombre '{nombre}'."
            else:
                Servicios.objects.create(
                    nombre=nombre,
                    descripcion=descripcion,
                    precio=precio,
                    estado=estado,
                )
                return redirect('/aservicios')
        else:
            mensaje = "Completa el nombre y la descripción, e ingresa un precio válido mayor o igual a cero."

    query = request.GET.get('q', '').strip()
    queryset = Servicios.objects.all().order_by('nombre')

    if query:
        queryset = queryset.filter(
            Q(nombre__icontains=query) |
            Q(descripcion__icontains=query)
        )

    total_servicios = Servicios.objects.count()
    servicios_activos = Servicios.objects.filter(estado=True).count()
    servicios_inactivos = max(total_servicios - servicios_activos, 0)

    context = {
        'servicios': queryset,
        'query': query,
        'mensaje': mensaje,
        'total_servicios': total_servicios,
        'servicios_activos': servicios_activos,
        'servicios_inactivos': servicios_inactivos,
    }
    return render(request, 'Administrador/servicios.html', context)

def admin_huespedes(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    mensaje = None

    if request.method == 'POST':
        tipo_identificacion = request.POST.get('tipo', '').strip()
        identificacion = request.POST.get('identificacion', '').strip()
        nombres = request.POST.get('nombres', '').strip()
        apellidos = request.POST.get('apellidos', '').strip()
        telefono = request.POST.get('telefono', '').strip()
        email = request.POST.get('email', '').strip()
        nacionalidad = request.POST.get('nacionalidad', '').strip()

        if all([tipo_identificacion, identificacion, nombres, apellidos, telefono, email, nacionalidad]):
            huesped_activo = Huesped.objects.filter(
                identificacion=identificacion,
                estado=True,
            ).first()
            if huesped_activo:
                messages.warning(
                    request,
                    f"El huésped con identificación '{identificacion}' ya se encuentra registrado y activo.",
                )
                return redirect('/ahuespedes')

            huesped_inactivo = Huesped.objects.filter(
                identificacion=identificacion,
                estado=False,
            ).first()
            if huesped_inactivo:
                huesped_inactivo.tipo = tipo_identificacion
                huesped_inactivo.nombres = nombres
                huesped_inactivo.apellidos = apellidos
                huesped_inactivo.email = email
                huesped_inactivo.telefono = telefono
                huesped_inactivo.nacionalidad = nacionalidad
                huesped_inactivo.estado = True
                huesped_inactivo.save(update_fields=[
                    'tipo', 'nombres', 'apellidos', 'email',
                    'telefono', 'nacionalidad', 'estado',
                ])
                messages.success(
                    request,
                    'El huésped inactivo fue reactivado y actualizado correctamente.',
                )
                return redirect('/ahuespedes')
            else:
                Huesped.objects.create(
                    tipo=tipo_identificacion,
                    identificacion=identificacion,
                    nombres=nombres,
                    apellidos=apellidos,
                    telefono=telefono,
                    email=email,
                    nacionalidad=nacionalidad,
                    estado=True,
                )
                messages.success(request, 'El huésped se registró correctamente.')
                return redirect('/ahuespedes')
        else:
            mensaje = "Por favor completa los campos obligatorios del huésped."

    query = request.GET.get('q', '').strip()
    queryset = Huesped.objects.all().order_by('-id')

    if query:
        queryset = queryset.filter(
            Q(identificacion__icontains=query) |
            Q(nombres__icontains=query) |
            Q(apellidos__icontains=query) |
            Q(email__icontains=query)
        )

    context = {
        'huespedes': queryset,
        'query': query,
        'mensaje': mensaje,
        'total_huespedes': Huesped.objects.count(),
    }
    return render(request, 'Administrador/huespedes.html', context)

def admin_pagos(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    _cancelar_reservas_pendientes_vencidas()
    mensaje = None
    hoy = timezone.localdate()

    if request.method == 'POST':
        reserva_id = request.POST.get('reserva_id')
        monto = request.POST.get('monto')
        fecha = request.POST.get('fecha') or hoy
        metodo = request.POST.get('metodo_pago', '').strip()
        num_recibo = request.POST.get('referencia', '').strip()

        try:
            monto_decimal = Decimal(monto or '')
        except (InvalidOperation, TypeError, ValueError):
            monto_decimal = Decimal('0')

        reserva = Reserva.objects.filter(id=reserva_id).first() if reserva_id else None
        usuario = Usuario.objects.filter(
            id=request.session.get('usuario_id'),
            estado=True,
            id_Rol__nombre__iexact='administrador',
        ).first()
        if reserva and usuario and metodo and monto_decimal.is_finite() and monto_decimal > 0:
            Pago.objects.create(
                id_Reserva=reserva,
                id_Usuario=usuario,
                monto=monto_decimal,
                fecha=fecha,
                metodo=metodo,
                num_recibo=num_recibo,
            )
            return redirect('/apagos')
        else:
            mensaje = "Selecciona una reserva, un método de pago e ingresa un monto mayor que cero."

    query = request.GET.get('q', '').strip()
    metodo = request.GET.get('metodo', '').strip()

    queryset = Pago.objects.select_related('id_Reserva__id_Huesped', 'id_Usuario').order_by('-fecha', '-id')

    if query:
        queryset = queryset.filter(
            Q(id_Reserva__codigo__icontains=query) |
            Q(id_Reserva__id_Huesped__nombres__icontains=query) |
            Q(id_Reserva__id_Huesped__apellidos__icontains=query) |
            Q(num_recibo__icontains=query)
        )

    if metodo:
        queryset = queryset.filter(metodo=metodo)

    total_recaudado = Pago.objects.aggregate(total=Sum('monto'))['total'] or 0
    total_pagos = Pago.objects.count()

    context = {
        'pagos': queryset,
        'reservas': Reserva.objects.select_related('id_Huesped').order_by('-id'),
        'query': query,
        'metodo_filtro': metodo,
        'fecha_hoy': hoy,
        'mensaje': mensaje,
        'total_recaudado': total_recaudado,
        'total_pagos': total_pagos,
    }
    return render(request, 'Administrador/apagos.html', context)

def admin_info_hotel(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied

    hotel = Hotel.objects.first()

    context = {
        'hotel': hotel,
        'total_habitaciones': Habitacion.objects.count(),
        'total_tipos': Tipo_habitacion.objects.count(),
        'servicios_activos': Servicios.objects.filter(estado=True).count(),
        'total_huespedes': Huesped.objects.count(),
        'tipos_habitacion': Tipo_habitacion.objects.all().order_by('nombre'),
        'servicios': Servicios.objects.filter(estado=True).order_by('nombre'),
    }
    return render(request, 'Administrador/infohotel.html', context)


def admin_editar_habitacion(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    _cancelar_reservas_pendientes_vencidas()
    if request.method == 'POST':
        habitacion = Habitacion.objects.filter(id=id).first()
        if habitacion:
            hotel_id = request.POST.get('id_Hotel')
            tipo_id = request.POST.get('id_Tipo_habitacion')
            numero = request.POST.get('numero', '').strip()
            piso = request.POST.get('piso', '').strip()
            capacidad = request.POST.get('capacidad', '').strip()
            try:
                precio = Decimal(request.POST.get('precio') or '')
            except (InvalidOperation, TypeError, ValueError):
                precio = Decimal('-1')

            if not all([hotel_id, tipo_id, numero, piso, capacidad]) or not precio.is_finite() or precio < 0 or not capacidad.isdigit() or int(capacidad) < 1:
                messages.error(request, 'Revisa los campos de habitación: precio y capacidad deben ser válidos.')
            elif not Hotel.objects.filter(id=hotel_id).exists() or not Tipo_habitacion.objects.filter(id=tipo_id).exists():
                messages.error(request, 'El hotel o tipo de habitación seleccionado no existe.')
            elif Habitacion.objects.filter(numero__iexact=numero).exclude(id=id).exists():
                messages.error(request, f'Ya existe la habitación #{numero} en la base de datos.')
            else:
                habitacion.id_Hotel_id = hotel_id
                habitacion.id_Tipo_habitacion_id = tipo_id
                habitacion.numero = numero
                habitacion.precio = precio
                habitacion.piso = piso
                habitacion.capacidad = capacidad
                habitacion.estado = request.POST.get('estado') == '1'
                if request.FILES.get('imagen'):
                    habitacion.imagen = request.FILES['imagen']
                habitacion.save()
                messages.success(request, 'La habitación se actualizó correctamente.')
        else:
            messages.error(request, 'No se encontró la habitación solicitada.')
    return redirect('/ahabitaciones')


def admin_eliminar_habitacion(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    _cancelar_reservas_pendientes_vencidas()
    if request.method == 'POST':
        habitacion = Habitacion.objects.filter(id=id).first()
        if habitacion:
            habitacion.estado = False
            habitacion.save(update_fields=['estado'])
            messages.success(request, 'La habitación quedó marcada como no disponible.')
        else:
            messages.error(request, 'No se encontró la habitación solicitada.')
    return redirect('/ahabitaciones')


def admin_editar_tipo_habitacion(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    if request.method == 'POST':
        tipo = Tipo_habitacion.objects.filter(id=id).first()
        nombre = request.POST.get('nombre', '').strip()
        descripcion = request.POST.get('descripcion', '').strip()
        if not tipo:
            messages.error(request, 'No se encontró el tipo de habitación solicitado.')
        elif not nombre or not descripcion:
            messages.error(request, 'Completa el nombre y la descripción.')
        elif Tipo_habitacion.objects.filter(nombre__iexact=nombre).exclude(id=id).exists():
            messages.error(request, f'Ya existe un tipo de habitación llamado "{nombre}".')
        else:
            tipo.nombre = nombre
            tipo.descripcion = descripcion
            tipo.save()
            messages.success(request, 'El tipo de habitación se actualizó correctamente.')
    return redirect('/atipohab')


def admin_eliminar_tipo_habitacion(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    if request.method == 'POST':
        tipo = Tipo_habitacion.objects.filter(id=id).first()
        if not tipo:
            messages.error(request, 'No se encontró el tipo de habitación solicitado.')
        elif Habitacion.objects.filter(id_Tipo_habitacion=tipo).exists():
            messages.error(request, 'No se puede eliminar el tipo mientras tenga habitaciones asociadas.')
        else:
            tipo.delete()
            messages.success(request, 'El tipo de habitación se eliminó correctamente.')
    return redirect('/atipohab')


def admin_editar_servicio(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    if request.method == 'POST':
        servicio = Servicios.objects.filter(id=id).first()
        nombre = request.POST.get('nombre', '').strip()
        descripcion = request.POST.get('descripcion', '').strip()
        try:
            precio = Decimal(request.POST.get('precio') or '')
        except (InvalidOperation, TypeError, ValueError):
            precio = Decimal('-1')
        if not servicio:
            messages.error(request, 'No se encontró el servicio solicitado.')
        elif not nombre or not descripcion or not precio.is_finite() or precio < 0:
            messages.error(request, 'Completa los campos y escribe un precio válido mayor o igual a cero.')
        elif Servicios.objects.filter(nombre__iexact=nombre).exclude(id=id).exists():
            messages.error(request, f'Ya existe un servicio llamado "{nombre}".')
        else:
            servicio.nombre = nombre
            servicio.descripcion = descripcion
            servicio.precio = precio
            servicio.estado = request.POST.get('estado') == '1'
            servicio.save()
            messages.success(request, 'El servicio se actualizó correctamente.')
    return redirect('/aservicios')


def admin_eliminar_servicio(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    if request.method == 'POST':
        servicio = Servicios.objects.filter(id=id).first()
        if servicio:
            servicio.delete()
            messages.success(request, 'El servicio se eliminó de la base de datos.')
        else:
            messages.error(request, 'No se encontró el servicio solicitado.')
    return redirect('/aservicios')


def admin_editar_huesped(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    if request.method == 'POST':
        huesped = Huesped.objects.filter(id=id).first()
        identificacion = request.POST.get('identificacion', '').strip()
        if not huesped:
            messages.error(request, 'No se encontró el huésped solicitado.')
        elif not all(request.POST.get(key, '').strip() for key in (
            'tipo', 'identificacion', 'nombres', 'apellidos', 'email',
            'telefono', 'nacionalidad',
        )):
            messages.error(request, 'Completa todos los campos del huésped.')
        elif Huesped.objects.filter(identificacion=identificacion).exclude(id=id).exists():
            messages.error(request, f'La identificación "{identificacion}" ya está registrada.')
        else:
            for field in ('tipo', 'identificacion', 'nombres', 'apellidos', 'email', 'telefono', 'nacionalidad'):
                setattr(huesped, field, request.POST.get(field, '').strip())
            huesped.estado = request.POST.get('estado', '1') == '1'
            huesped.save()
            messages.success(request, 'El huésped se actualizó correctamente.')
    return redirect('/ahuespedes')


def admin_eliminar_huesped(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    if request.method == 'POST':
        huesped = Huesped.objects.filter(id=id).first()
        if huesped:
            huesped.estado = False
            huesped.save(update_fields=['estado'])
            messages.success(request, 'El huésped quedó marcado como inactivo.')
        else:
            messages.error(request, 'No se encontró el huésped solicitado.')
    return redirect('/ahuespedes')


def admin_editar_reserva(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    _cancelar_reservas_pendientes_vencidas()
    if request.method == 'POST':
        reserva = Reserva.objects.filter(id=id).first()
        if not reserva:
            messages.error(request, 'No se encontró la reserva solicitada.')
            return redirect('/areservas')

        codigo = request.POST.get('codigo', '').strip()
        huesped_id = request.POST.get('id_Huesped')
        habitacion_id = request.POST.get('id_Habitacion')
        fecha_in = request.POST.get('fecha_checkin')
        fecha_out = request.POST.get('fecha_checkout')
        cantidad = request.POST.get('cantidad_personas', '').strip()
        promocion_id = request.POST.get('id_Promocion') or None
        try:
            cantidad_int = int(cantidad)
            monto = Decimal(request.POST.get('monto_total') or '')
        except (InvalidOperation, TypeError, ValueError):
            cantidad_int, monto = 0, Decimal('-1')
        fecha_inicio = parse_date(fecha_in or '')
        fecha_salida = parse_date(fecha_out or '')
        hoy = timezone.localdate()
        estado_anterior = reserva.estado
        estado_nuevo = estado_anterior
        if estado_anterior == 'Cancelada' or (
            estado_anterior == 'Ocupada'
            and fecha_inicio
            and fecha_inicio > hoy
        ):
            estado_nuevo = 'Pendiente'
        habitacion = Habitacion.objects.filter(id=habitacion_id).first()
        huesped = Huesped.objects.filter(id=huesped_id).first()
        if not all([codigo, fecha_inicio, fecha_salida]) or cantidad_int < 1 or not monto.is_finite() or monto < 0:
            messages.error(request, 'Revisa el código, las fechas, la cantidad de personas y el monto.')
        elif fecha_inicio < hoy or fecha_salida < hoy:
            messages.error(request, 'Las fechas de check-in y check-out deben ser desde hoy en adelante.')
        elif fecha_salida <= fecha_inicio:
            messages.error(request, 'La fecha de check-out debe ser posterior a la fecha de check-in.')
        elif not habitacion or not huesped or (
            not huesped.estado and huesped.id != reserva.id_Huesped_id
        ) or (
            not habitacion.estado and habitacion.id != reserva.id_Habitacion_id
        ):
            messages.error(request, 'Selecciona un huésped y una habitación activos.')
        elif not str(habitacion.capacidad).isdigit() or cantidad_int > int(habitacion.capacidad):
            messages.error(request, 'La cantidad de personas supera la capacidad de la habitación.')
        elif Reserva.objects.filter(codigo__iexact=codigo).exclude(id=id).exists():
            messages.error(request, f'El código "{codigo}" ya pertenece a otra reserva.')
        elif estado_nuevo not in ('Cancelada',) + RESERVA_ESTADOS_COMPLETADOS and _reservas_se_solapan(
            habitacion,
            fecha_inicio,
            fecha_salida,
            excluir_reserva_id=id,
        ):
            messages.error(request, 'La habitación no está disponible para esas fechas.')
        elif (
            (
                habitacion.id != reserva.id_Habitacion_id
                or estado_anterior == 'Cancelada'
            )
            and estado_nuevo not in ('Cancelada',) + RESERVA_ESTADOS_COMPLETADOS
            and not _habitacion_disponible_para_fechas(
                habitacion,
                fecha_inicio,
                fecha_salida,
                excluir_reserva_id=id,
            )
        ):
            messages.error(request, 'La habitación seleccionada no está disponible para esas fechas.')
        elif promocion_id and not Promocion.objects.filter(id=promocion_id).exists():
            messages.error(request, 'La promoción seleccionada no existe.')
        else:
            habitacion_anterior_id = reserva.id_Habitacion_id
            reserva.codigo = codigo
            reserva.id_Huesped = huesped
            reserva.id_Habitacion = habitacion
            reserva.id_Promocion_id = promocion_id
            reserva.fecha_checkin = fecha_inicio
            reserva.fecha_checkout = fecha_salida
            reserva.cantidad_personas = str(cantidad_int)
            reserva.monto_total = monto
            reserva.estado = estado_nuevo
            reserva.save()
            if (
                habitacion_anterior_id != habitacion.id
                or estado_anterior == 'Cancelada'
            ):
                _sincronizar_habitacion_despues_reserva(habitacion_anterior_id)
            _sincronizar_habitacion_despues_reserva(habitacion.id)
            _cancelar_reservas_pendientes_vencidas()
            reserva.refresh_from_db()
            if reserva.estado == 'Cancelada':
                messages.warning(request, 'La reserva quedó cancelada porque su fecha de check-in ya venció.')
            else:
                messages.success(request, f'La reserva se actualizó y quedó en estado {reserva.estado}.')
    return redirect('/areservas')


def admin_cancelar_reserva(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    _cancelar_reservas_pendientes_vencidas()
    if request.method == 'POST':
        reserva = Reserva.objects.filter(id=id).first()
        if not reserva:
            messages.error(request, 'No se encontró la reserva solicitada.')
        elif reserva.estado == 'Cancelada':
            messages.info(request, 'La reserva ya estaba cancelada.')
        elif reserva.estado not in RESERVA_ESTADOS_SIN_CHECKIN:
            messages.error(request, 'Solo se pueden cancelar reservas pendientes o confirmadas.')
        else:
            habitacion_id = reserva.id_Habitacion_id
            reserva.estado = 'Cancelada'
            reserva.save(update_fields=['estado'])
            _sincronizar_habitacion_despues_reserva(habitacion_id)
            messages.success(request, f'La reserva {reserva.codigo} fue cancelada.')
    return redirect('/areservas')


def admin_usuarios(request):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    mensaje = None
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        nombres = request.POST.get('nombres', '').strip()
        apellidos = request.POST.get('apellidos', '').strip()
        rol_id = request.POST.get('id_Rol')
        estado_form = request.POST.get('estado', '1')
        if not all([username, email, password, nombres, apellidos, rol_id]):
            mensaje = 'Completa todos los campos obligatorios del usuario.'
        elif not Rol.objects.filter(id=rol_id).exists():
            mensaje = 'Selecciona un rol válido.'
        elif estado_form not in ('0', '1'):
            mensaje = 'Selecciona un estado válido para el usuario.'
        else:
            identidad = Q(username=username) | Q(email=email)
            usuario_activo = Usuario.objects.filter(identidad, estado=True).first()
            usuarios_inactivos = list(
                Usuario.objects.filter(identidad, estado=False).order_by('id')[:2]
            )
            if usuario_activo:
                mensaje = 'El usuario o correo ya existe y está activo.'
            elif len(usuarios_inactivos) > 1:
                mensaje = (
                    'El usuario o correo coincide con más de un registro inactivo. '
                    'Revisa esos registros antes de guardar para evitar duplicados.'
                )
            elif usuarios_inactivos:
                usuario = usuarios_inactivos[0]
                usuario.id_Rol_id = rol_id
                usuario.username = username
                usuario.email = email
                usuario.password = password
                usuario.nombres = nombres
                usuario.apellidos = apellidos
                usuario.estado = True
                if request.FILES.get('imagen'):
                    usuario.imagen = request.FILES['imagen']
                usuario.save()
                messages.success(request, 'El usuario inactivo fue reactivado y actualizado.')
                return redirect('/ausuarios')
            else:
                Usuario.objects.create(
                    username=username,
                    email=email,
                    password=password,
                    nombres=nombres,
                    apellidos=apellidos,
                    id_Rol_id=rol_id,
                    estado=estado_form == '1',
                    imagen=request.FILES.get('imagen'),
                )
                return redirect('/ausuarios')

    query = request.GET.get('q', '').strip()
    usuarios = Usuario.objects.select_related('id_Rol').order_by('-id')
    if query:
        usuarios = usuarios.filter(
            Q(nombres__icontains=query) | Q(apellidos__icontains=query) |
            Q(username__icontains=query) | Q(email__icontains=query)
        )
    return render(request, 'Administrador/usuarios.html', {
        'usuarios': usuarios,
        'roles': Rol.objects.all(),
        'query': query,
        'mensaje': mensaje,
        'total_usuarios': Usuario.objects.count(),
        'usuarios_activos': Usuario.objects.filter(estado=True).count(),
        'usuarios_inactivos': Usuario.objects.filter(estado=False).count(),
    })


def admin_editar_usuario(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    if request.method == 'POST':
        usuario = Usuario.objects.filter(id=id).first()
        if not usuario:
            messages.error(request, 'No se encontró el usuario solicitado.')
        else:
            username = request.POST.get('username', '').strip()
            email = request.POST.get('email', '').strip()
            rol_id = request.POST.get('id_Rol')
            nombres = request.POST.get('nombres', '').strip()
            apellidos = request.POST.get('apellidos', '').strip()
            estado_form = request.POST.get('estado', '1')
            if (
                not all([username, email, nombres, apellidos, rol_id]) or
                not Rol.objects.filter(id=rol_id).exists() or
                estado_form not in ('0', '1')
            ):
                messages.error(request, 'Completa los campos y selecciona un rol válido.')
            elif usuario.id == request.session.get('usuario_id') and (
                estado_form != '1' or
                not Rol.objects.filter(id=rol_id, nombre__iexact='administrador').exists()
            ):
                messages.error(request, 'No puedes desactivar ni cambiar el rol de tu propio usuario administrador.')
            else:
                conflicto_username = Usuario.objects.filter(
                    username=username
                ).exclude(id=id).first()
                conflicto_email = Usuario.objects.filter(
                    email=email
                ).exclude(id=id).first()
                if conflicto_username or conflicto_email:
                    conflictos = []
                    if conflicto_username:
                        estado = 'activo' if conflicto_username.estado else 'inactivo'
                        conflictos.append(f'el nombre de usuario pertenece a otro registro {estado}')
                    if conflicto_email:
                        estado = 'activo' if conflicto_email.estado else 'inactivo'
                        conflictos.append(f'el correo pertenece a otro registro {estado}')
                    messages.error(
                        request,
                        f'No se guardaron los cambios: {" y ".join(conflictos)}.',
                    )
                else:
                    usuario.username = username
                    usuario.email = email
                    usuario.nombres = nombres
                    usuario.apellidos = apellidos
                    usuario.id_Rol_id = rol_id
                    usuario.estado = estado_form == '1'
                    if request.POST.get('password'):
                        usuario.password = request.POST['password']
                    if request.FILES.get('imagen'):
                        usuario.imagen = request.FILES['imagen']
                    usuario.save()
                    messages.success(request, 'El usuario se actualizó correctamente.')
    return redirect('/ausuarios')


def admin_eliminar_usuario(request, id):
    denied = _admin_access_denied(request)
    if denied:
        return denied
    if request.method == 'POST':
        usuario = Usuario.objects.filter(id=id).first()
        if not usuario:
            messages.error(request, 'No se encontró el usuario solicitado.')
        elif usuario.id == request.session.get('usuario_id'):
            messages.error(request, 'No puedes desactivar tu propio usuario administrador.')
        else:
            usuario.estado = False
            usuario.save(update_fields=['estado'])
            messages.success(request, 'El usuario quedó marcado como inactivo.')
    return redirect('/ausuarios')
#endregion