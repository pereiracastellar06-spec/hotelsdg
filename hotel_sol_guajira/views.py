from datetime import datetime
from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.shortcuts import render, redirect
import random
from django.db import connection, IntegrityError
from django.core.paginator import Paginator  # Importar el paginador
from django.http import JsonResponse
from hotel_sol_guajira.models import Huesped, Usuario,  Rol, Habitacion, Promocion, Reserva, Tipo_habitacion,Hotel,Servicios
from django.db.models import Q
from django.core.mail import send_mail
from django.conf import settings

TRANSICIONES_ESTADO_RESERVA = {
    'Pendiente': {'Pendiente', 'Confirmada', 'Cancelada'},
    'Confirmada': {'Confirmada', 'Cancelada', 'Completada', 'Ocupada'},
    'Ocupada': {'Ocupada', 'Completada'},
    'Cancelada': {'Cancelada', 'Pendiente'},
    'Completada': {'Completada'},
}


def home(request):
    return render(request, 'home.html')

def info_hotel(request):
    return render(request, 'nosotros.html')


def login(request):
    if request.method == "POST":
        usr = request.POST.get('txtUsername')
        pas = request.POST.get('txtPassword')
        
        if usr and pas:
            usuario = Usuario.objects.filter(email=usr, password=pas, estado=True).first()
            
            if usuario:
                request.session['usuario_id'] = usuario.id
                request.session['usuario_nombre'] = usuario.nombres
                request.session['usuario_nombre_completo'] = f'{usuario.nombres} {usuario.apellidos}'.strip()
                request.session['rol_nombre'] = usuario.id_Rol.nombre
                
                
                if usuario.id_Rol.nombre.lower() == 'administrador':
                    return redirect('/ahome')
                
                elif usuario.id_Rol.nombre.lower() == 'recepcionista':
                    return redirect('/rhome')
                
            else:
                return render(request, 'login.html', {'error': 'Usuario o contraseña incorrectos'})

    return render(request, 'login.html')
    
def logout(request):
    auth_logout(request)
    return redirect('/login')

#region usuarios
def registrarusuario(request):
    if request.method == "POST":
        id_Rol = request.POST.get('cboRol')
        usr = request.POST.get('txtusr')
        ema = request.POST.get('txtEma')
        pasw = request.POST.get('txtPasw')
        nom = request.POST.get('txtNom')
        ape = request.POST.get('txtApe')
        est = request.POST.get('estado', '').strip()
        img = request.POST.get('txtImg')
        
        if id_Rol and usr and ema and pasw and nom and ape and est:
            if Usuario.objects.filter(email=ema).exists():
                roles = Rol.objects.all()
                return render(request, 'usuarios/registrar.html', {
                    'error': f'El usuario con email {ema} ya está registrado.',
                    'roles': roles,
                    'registrar_mode': True
                })

            try:
                rol_obj = Rol.objects.get(id=id_Rol)
                
                usuario = Usuario()
                usuario.id_Rol = rol_obj
                usuario.username = usr
                usuario.email = ema
                usuario.password = pasw
                usuario.nombres = nom
                usuario.apellidos = ape
                usuario.estado = est
                usuario.imagen = img
                usuario.save()

                return redirect("/login")

            except IntegrityError:
                roles = Rol.objects.all()
                return render(request, 'usuarios/registrar.html', {
                    'error': f'El usuario con email {ema} ya está registrado.',
                    'roles': roles,
                    'registrar_mode': True
                })
        else:
            roles = Rol.objects.all()
            return render(request, 'usuarios/registrar.html', {
                'error': 'Por favor completa todos los campos obligatorios.',
                'roles': roles,
                'registrar_mode': True
            })
            

    roles = Rol.objects.all()
    return render(request, 'usuarios/registrar.html', {
        "roles": roles,
        "registrar_mode": True
    })

def admin_home(request):
    if not request.session.get('usuario_id'):
        return redirect('login')


    nombre_usuario = request.session.get('usuario_nombre', 'Administrador')
    return render(request, 'Administrador/Hadmin.html',  {'nombre_usuario': nombre_usuario,})

def recepcion_home(request):
    if not request.session.get('usuario_id'):
        return redirect('/login')

    nombre_usuario = request.session.get('usuario_nombre', 'Recepcionista')
    return render(request, 'recepcion/Hrecep.html', {'nombre_usuario': nombre_usuario})

def actualizarusuario(request, idu):
    if not request.session.get('usuario_id'):
        return redirect('/login')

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
def _guardar_o_reactivar_huesped(request):
    tip = request.POST.get('cboTip')
    iden = request.POST.get('txtNum')
    nom = request.POST.get('txtNom')
    ape = request.POST.get('txtApe')
    ema = request.POST.get('txtEma')
    tel = request.POST.get('txtTel')
    nac = request.POST.get('cboNac') or request.POST.get('txtNac')
    est = (request.POST.get('estado') or request.POST.get('cboEst') or '').strip()

    if not (tip and iden and nom and ape and ema and tel and nac and est in ('0', '1')):
        return 'Por favor completa todos los campos obligatorios.'

    if Huesped.objects.filter(identificacion=iden, estado=True).exists():
        return f'El huésped con identificación {iden} ya está registrado y activo.'

    huesped = Huesped.objects.filter(
        identificacion=iden,
        estado=False
    ).first()
    if huesped is None:
        huesped = Huesped(identificacion=iden)
        huesped.estado = est == '1'
    else:
        huesped.estado = True

    huesped.tipo = tip
    huesped.nombres = nom
    huesped.apellidos = ape
    huesped.email = ema
    huesped.telefono = tel
    huesped.nacionalidad = nac
    huesped.save()
    return None


def registrarhuespedes(request):
    if request.method == "POST":
        error = _guardar_o_reactivar_huesped(request)
        if error:
            return render(request, 'huespedes/registrarhuesped.html', {
                'error': error
            })

        return redirect("/lhuespedes")

    return render(request, 'huespedes/registrarhuesped.html')

def listarhuespedes(request):
    if request.method == "POST":
        error = _guardar_o_reactivar_huesped(request)
        if error:
            return render(request, 'huespedes/listahuesped.html', {
                'error': error,
                'huespedes': Huesped.objects.filter(estado=True)
            })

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
    if request.method == "POST":
        num = request.POST.get('txtNum')
        pis = request.POST.get('txtPis')
        cap = request.POST.get('txtCap')
        prec = request.POST.get('txtPrec')
        tip = request.POST.get('cboTip')
        est = request.POST.get('cboEst')
        img = request.POST.get('txtImg')
        
        if num and pis and cap and prec and tip and est:
            if Habitacion.objects.filter(numero=num).exists():
                tipo = Tipo_habitacion.objects.all()
                return render(request, 'habitacion/registrar.html', {
                    'error': f'La Habitación numero {num} ya existe',
                    'tipo': tipo})
                
            try:
                tipo_obj = Tipo_habitacion.objects.first()
                
                habitacion = Habitacion()
                habitacion.numero =num
                habitacion.piso = pis
                habitacion.capacidad = cap
                habitacion.precio =prec
                habitacion.id_Tipo_habitacion = tipo_obj
                habitacion.estado = est
                habitacion.imagen = img
                habitacion.save()
                
                return redirect("/lhabitaciones")
            except IntegrityError:
                tipo = Tipo_habitacion.objects.all()
                return render(request, 'habiracion/registrar.html', {
                    'error': 'Ocurrió un error de integridad al guardar la habitación.',
                    'tipo': tipo
                    })
                
    tipo = Tipo_habitacion.objects.all()
    return render(request, 'habitacion/registrar.html', {'tipo': tipo})

def listarhabitaciones(request):
    habitaciones = Habitacion.objects.all()
    return render(request, 'habitacion/listar.html', {'habitaciones': habitaciones})
#endregion

#region reservas
def crear_reserva(request):
    habitaciones = Habitacion.objects.all()
    huespedes = Huesped.objects.filter(estado='1')
    promociones = Promocion.objects.all()
    reservas = Reserva.objects.all()
    
    mensaje = None
    
    if request.method == 'POST':
        cod = request.POST.get('txtCod')
        idhues = request.POST.get('cboHues')
        idhab = request.POST.get('cboHab')
        idprom = request.POST.get('cboPro')
        fecheckin = request.POST.get('txtFec_in')
        fecheckout = request.POST.get('txtFec_out')
        cantper = request.POST.get('cboCant')
        montot = request.POST.get('txtMontot')
        
        if fecheckin >= fecheckout:
            mensaje = "La salida (Check-out) debe ser posterior a la de entrada (Check-in)."
        else:
            habitacion = Habitacion.objects.get(id=idhab)
            if int(cantper) > int(habitacion.capacidad):
                mensaje = f"La cantidad de personas supera la capacidad máxima de la habitación ({habitacion.capacidad})."
            else:
                reservas_existentes = Reserva.objects.filter(
                    id_Habitacion=habitacion,
                    estado__in=['Pendiente', 'Confirmada', 'Ocupada']
                ).filter(
                    fecha_checkin__lt=fecheckout,
                    fecha_checkout__gt=fecheckin
                )
                
                if reservas_existentes.exists():
                    mensaje = "La habitación no está disponible para las fechas seleccionadas."
                else:
                    huesped = Huesped.objects.get(id=idhues)
                    
                    promocion = None
                    if idprom:
                        promocion = Promocion.objects.get(id=idprom)
                    
                    Reserva.objects.create(
                        codigo=cod,
                        id_Huesped=huesped,
                        id_Habitacion=habitacion,
                        id_Promocion=promocion,
                        fecha_checkin=fecheckin,
                        fecha_checkout=fecheckout,
                        cantidad_personas=cantper,
                        estado='Pendiente',
                        monto_total=montot,
                        fecha=datetime.now().date()
                    )
                    return redirect('/creservas')
                    
    context = {
        'habitaciones': habitaciones,
        'huespedes': huespedes,
        'promociones': promociones,
        'reservas': reservas,
        'mensaje': mensaje
    }
    return render(request, 'reservas/crear.html', context)

def listar_reservas(request):
    if request.method == 'POST':
            cod = request.POST.get('txtCod')
            idhues = request.POST.get('cboHues')
            idhab = request.POST.get('cboHab')
            idprom = request.POST.get('cboPro')
            fecheckin = request.POST.get('txtFec_in')
            fecheckout = request.POST.get('txtFec_out')
            cantper = request.POST.get('cboCant')
            montot = request.POST.get('txtMontot')
            est = request.POST.get('cboEst', '').strip()
            if cod and idhues and idhab and idprom and fecheckin  and fecheckout and cantper and montot:
                if not Reserva.objects.fiter(codigo=cod).exists():
                    reserva = Reserva()
                    reserva.codigo = cod
                    reserva.id_Huesped = idhues
                    reserva.id_Habitacion = idhab
                    reserva.id_Promocion = idprom
                    reserva.fecha_checkin = fecheckin
                    reserva.fecha_checkout = fecheckout
                    reserva.cantidad_personas = cantper
                    reserva.monto_total = montot
                    reserva.estado = est
                    reserva.save()
            return redirect('/creservas')
    reservas = Reserva.objects.all()
    return render(request, 'reservas/crear.html' , {'reservas': reservas})

def buscar_reservas(request):
    query = request.GET.get('q', '').strip()
    
    if query:
        reservas = Reserva.objects.filter(
            Q(codigo__iexact=query) |
            Q(id_Huesped__identificacion__icontains=query)
        )
    else:
        reservas = Reserva.objects.none()
        
    huespedes = Huesped.objects.all()
    habitaciones = Habitacion.objects.all()
    promociones = Promocion.objects.all()
    
    context = {
        'reservas': reservas,
        'huespedes': huespedes,
        'habitaciones': habitaciones,
        'promociones': promociones,
    }
    return render(request, 'reservas/crear.html', context)

def modificar_reserva(request, id):
    try:
        reserva = Reserva.objects.get(id=id)
    except Reserva.DoesNotExist:
        return redirect('/creservas')

    error = None
    if request.method == 'POST':
        estado_solicitado = (
            'Pendiente'
            if reserva.estado == 'Cancelada'
            else request.POST.get('estado')
        )
        estados_validos = {estado for estado, _ in Reserva.ESTADOS_RESERVA}
        estados_permitidos = TRANSICIONES_ESTADO_RESERVA.get(reserva.estado, set())

        if estado_solicitado not in estados_validos:
            error = 'Seleccione un estado válido para la reserva.'
        elif estado_solicitado not in estados_permitidos:
            error = f'No se puede cambiar el estado de {reserva.estado} a {estado_solicitado}.'
        else:
            reserva.codigo = request.POST.get('txtCod')
            idhues = request.POST.get('cboHues')
            idhab = request.POST.get('cboHab')
            idprom = request.POST.get('cboPro')

            if idhues:
                reserva.id_Huesped = Huesped.objects.get(id=idhues)
            if idhab:
                reserva.id_Habitacion = Habitacion.objects.get(id=idhab)
            reserva.id_Promocion = Promocion.objects.get(id=idprom) if idprom else None
            reserva.fecha_checkin = request.POST.get('txtFec_in')
            reserva.fecha_checkout = request.POST.get('txtFec_out')
            reserva.cantidad_personas = request.POST.get('cboCant')
            reserva.monto_total = request.POST.get('txtMontot')
            reserva.estado = estado_solicitado
            
            reserva.save()
            return redirect('/creservas')
        
    huespedes = Huesped.objects.filter(estado='1')
    habitaciones = Habitacion.objects.all()
    promociones = Promocion.objects.all()
    estados_permitidos = TRANSICIONES_ESTADO_RESERVA.get(reserva.estado, set())
    context = {
        'reserva': reserva,
        'huespedes': huespedes,
        'habitaciones': habitaciones,
        'promociones': promociones,
        'error': error,
        'estados_disponibles': [
            (estado, etiqueta)
            for estado, etiqueta in Reserva.ESTADOS_RESERVA
            if estado in estados_permitidos
        ],
    }
    return render(request, 'reservas/modificar.html', context)

def cancelar_reserva(request, id):
    if request.method != 'POST':
        return redirect('/creservas')

    try:
        reserva = Reserva.objects.get(id=id)
    except Reserva.DoesNotExist:
        messages.error(request, 'No se encontró la reserva que intentas cancelar.')
        return redirect('/creservas')

    estado_actual = {'0': 'Pendiente', '1': 'Confirmada'}.get(reserva.estado, reserva.estado)
    if 'Cancelada' in TRANSICIONES_ESTADO_RESERVA.get(estado_actual, set()):
        reserva.estado = 'Cancelada'
        reserva.save(update_fields=['estado'])
        messages.success(request, f'La reserva {reserva.codigo} fue cancelada.')
    else:
        messages.error(request, f'No se puede cancelar una reserva en estado {reserva.estado}.')

    return redirect('/creservas')

def reactivar_reserva(request, id):
    if request.method != 'POST':
        return redirect('/creservas')

    try:
        reserva = Reserva.objects.get(id=id)
    except Reserva.DoesNotExist:
        messages.error(request, 'No se encontró la reserva que intentas reactivar.')
        return redirect('/creservas')

    if reserva.estado == 'Cancelada':
        reserva.estado = 'Pendiente'
        reserva.save(update_fields=['estado'])
        messages.success(request, f'La reserva {reserva.codigo} volvió al estado Pendiente.')
    else:
        messages.error(request, f'Solo se pueden reactivar reservas canceladas. Estado actual: {reserva.estado}.')

    return redirect('/creservas')
#endregion

#region servicios
def listarservicios(request):
    servicios = Servicios.objects.all()
    return render(request, 'servicios/listars.html', {'servicios': servicios})
#endregion

def consultar_disponibilidad(request):
    if not request.session.get('usuario_id'):
        return redirect('/login')

    tipos = Tipo_habitacion.objects.all()
    habitaciones_disponibles = None
    mensaje = None

    fecha_in = request.GET.get('txtFec_in')
    fecha_out = request.GET.get('txtFec_out')
    tipo_id = request.GET.get('cboTip')
    capacidad = request.GET.get('txtCap')

    if fecha_in and fecha_out:
        if fecha_in >= fecha_out:
            mensaje = "La fecha de salida (Check-out) debe ser posterior a la de entrada (Check-in)."
        else:
            reservas_cruzadas = Reserva.objects.filter(
                estado__in=['Pendiente', 'Confirmada', 'Ocupada'],
                fecha_checkin__lt=fecha_out,
                fecha_checkout__gt=fecha_in
            ).values_list('id_Habitacion_id', flat=True)

            habitaciones_disponibles = Habitacion.objects.filter(
                estado=True
            ).exclude(
                id__in=reservas_cruzadas
            )

            if tipo_id:
                habitaciones_disponibles = habitaciones_disponibles.filter(
                    id_Tipo_habitacion_id=tipo_id
                )
            if capacidad:
                habitaciones_disponibles = habitaciones_disponibles.filter(
                    capacidad__gte=int(capacidad)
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
    if not request.session.get('usuario_id'):
        return redirect('/login')

    fecha_hoy = datetime.now().date()

    if request.method == 'POST':
        reserva_id = request.POST.get('reserva_id')
        try:
            reserva = Reserva.objects.get(id=reserva_id)
        except (Reserva.DoesNotExist, ValueError):
            messages.error(request, 'La reserva seleccionada no existe.')
            return redirect('registrar_checkin')

        estado_actual = {'0': 'Pendiente', '1': 'Confirmada'}.get(reserva.estado, reserva.estado)
        if estado_actual not in ('Pendiente', 'Confirmada'):
            messages.error(request, 'Solo se puede registrar el check-in de una reserva pendiente o confirmada.')
        elif not (reserva.fecha_checkin <= fecha_hoy < reserva.fecha_checkout):
            messages.error(request, 'El check-in solo se puede registrar entre las fechas de llegada y salida.')
        elif not reserva.id_Habitacion.estado:
            messages.error(request, 'La habitación seleccionada no está disponible para check-in.')
        else:
            reserva.estado = 'Confirmada'
            reserva.save(update_fields=['estado'])
            reserva.id_Habitacion.estado = False
            reserva.id_Habitacion.save(update_fields=['estado'])
            messages.success(request, 'Check-in registrado correctamente.')

        return redirect('registrar_checkin')

    reservas = Reserva.objects.filter(
        estado__in=['Pendiente', 'Confirmada', '0', '1'],
        id_Habitacion__estado=True
    ).select_related('id_Huesped', 'id_Habitacion').order_by('fecha_checkin', 'codigo')
    reservas_disponibles = reservas.filter(
        fecha_checkin__lte=fecha_hoy,
        fecha_checkout__gt=fecha_hoy
    )

    return render(request, 'recepcion/checkin.html', {
        'reservas': reservas,
        'reservas_disponibles': reservas_disponibles,
        'fecha_hoy': fecha_hoy,
    })