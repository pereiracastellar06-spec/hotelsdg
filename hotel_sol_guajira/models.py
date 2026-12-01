from django.db import models


class Rol(models.Model):
    nombre = models.CharField(max_length=50)
    descripcion  = models.TextField()
    class Meta:
        db_table = 'rol'

class Usuario(models.Model):
    id_Rol = models.ForeignKey("Rol", on_delete=models.CASCADE, db_column="id_Rol")
    username = models.CharField(max_length=100)
    email = models.CharField(max_length=100)
    password = models.CharField(max_length=150)
    nombres = models.CharField(max_length=80)
    apellidos = models.CharField(max_length=100)
    estado = models.BooleanField(default=True)
    imagen = models.ImageField(
            upload_to='Usuario/',
            null=True,
            blank=True,
            verbose_name="Foto del de los Usuarios"
        )
    class Meta:
        db_table = 'usuario'



class Hotel(models.Model):
    id_Municipio = models.ForeignKey("Municipio", on_delete=models.CASCADE, db_column="id_Municipio")
    nombre = models.CharField(max_length=100)
    direccion = models.CharField(max_length=150)
    telefono = models.CharField(max_length=10)
    email = models.CharField(max_length=100)
    estado = models.BooleanField(default=True)
    imagen = models.ImageField(
            upload_to='Hotel/',
            null=True,
            blank=True,
            verbose_name="Foto del de los Hoteles"
        )
    class Meta:
        db_table = 'hotel'

class Habitacion(models.Model):
    id_Hotel = models.ForeignKey("Hotel", on_delete=models.CASCADE, db_column="id_Hotel")
    id_Tipo_habitacion = models.ForeignKey("Tipo_habitacion", on_delete=models.CASCADE, db_column="id_Tipo_habitacion")
    numero = models.CharField(max_length=10)
    precio = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    piso = models.CharField(max_length=100)
    capacidad = models.CharField(max_length=6)
    estado = models.BooleanField(default=True)
    imagen = models.ImageField(
            upload_to='Habitacion/',
            null=True,
            blank=True,
            verbose_name="Foto del de las Habitaciones"
        )
    class Meta:
        db_table = 'habitacion'

class Tipo_habitacion(models.Model):
    nombre = models.CharField(max_length=50)
    descripcion = models.TextField()
    class Meta:
        db_table = 'tipo_habitacion'


class Huesped(models.Model):
    tipo = models.CharField(max_length=45)
    identificacion = models.CharField(max_length=10)
    nombres = models.CharField(max_length=80)
    apellidos = models.CharField(max_length=100)
    email = models.CharField(max_length=100)
    telefono = models.CharField(max_length=10)
    nacionalidad = models.CharField(max_length=50)
    estado = models.BooleanField(default=True)
    class Meta:
        db_table = 'huesped'


class Reserva(models.Model):
    ESTADOS_RESERVA = [
        ('Pendiente', 'Pendiente'),
        ('Confirmada', 'Confirmada'),
        ('Ocupada', 'Ocupada'),
        ('Cancelada', 'Cancelada'),
        ('Completada', 'Completada'),
    ]
    
    codigo = models.CharField(max_length=10)
    id_Huesped = models.ForeignKey("Huesped", on_delete=models.CASCADE, db_column="id_Huesped")
    id_Habitacion = models.ForeignKey("Habitacion", on_delete=models.CASCADE, db_column="id_Habitacion")
    id_Promocion = models.ForeignKey("Promocion", on_delete=models.SET_NULL, null=True, blank=True, db_column="id_Promocion")
    fecha_checkin = models.DateField()
    fecha_checkout = models.DateField()
    cantidad_personas = models.CharField(max_length=6)
    estado = models.CharField(max_length=20, choices=ESTADOS_RESERVA, default='Pendiente')
    monto_total = models.DecimalField(max_digits=10, decimal_places=2)
    fecha = models.DateField()
    class Meta:
        db_table = 'reserva'


class Pago(models.Model):
    id_Reserva = models.ForeignKey("Reserva", on_delete=models.CASCADE, db_column="id_Reserva")
    id_Usuario = models.ForeignKey("Usuario", on_delete=models.CASCADE, db_column="id_Usuario")
    monto = models.DecimalField(max_digits=10, decimal_places=2)
    metodo = models.CharField(max_length=50)
    fecha = models.DateField()
    num_recibo = models.CharField(max_length=100)
    class Meta:
        db_table = 'Pago'


class Servicios(models.Model):
    nombre = models.CharField(max_length=100)
    descripcion = models.TextField()
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    estado = models.BooleanField(default=True)
    class Meta:
        db_table = 'servicios'

class Servicio_reserva(models.Model):
    id_Reserva = models.ForeignKey("Reserva", on_delete=models.CASCADE, db_column="id_Reserva")
    id_Servicio = models.ForeignKey("Servicios", on_delete=models.CASCADE, db_column="id_Servicios")
    cantidad = models.CharField(max_length=10)
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    fecha = models.DateField()
    class Meta:
        db_table = 'servicio_reserva'


class Municipio(models.Model):
    nombre = models.CharField(max_length=100)
    departamento = models.CharField(max_length=100)
    class Meta:
        db_table = 'municipio'


class Tarifa(models.Model):
    id_Tipo_habitacion = models.ForeignKey("Tipo_habitacion", on_delete=models.CASCADE, db_column="id_Tipo_habitacion")
    id_Temporada = models.ForeignKey("Temporada", on_delete=models.CASCADE, db_column="id_Temporada")
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    class Meta:
        db_table = 'tarifa'


class Temporada(models.Model):
    nombre = models.CharField(max_length=50)
    fecha_inicio = models. DateField()
    fecha_fin = models.DateField()
    class Meta:
        db_table = 'temporada'


class Factura(models.Model):
    id_Reserva = models.ForeignKey("reserva", on_delete=models.CASCADE, db_column="id_Reserva")
    numero_factura = models.CharField(max_length=50, unique=True)
    fecha = models.DateTimeField()
    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    impuesto = models.DecimalField(max_digits=10, decimal_places=2)
    total = models.DecimalField(max_digits=10, decimal_places=2)
    estado = models.BooleanField(default=True)
    class Meta:
        db_table = 'factura'


class Detalle_factura(models.Model):
    id_Factura = models.ForeignKey("Factura", on_delete=models.CASCADE, db_column="id_Factura")
    descripcion = models.TextField()
    cantidad = models.IntegerField()
    precio_unitario = models.DecimalField(max_digits=10, decimal_places=2)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    class Meta:
        db_table = 'detalle_factura'


class Promocion(models.Model):
    codigo = models.CharField(max_length=20, unique=True)
    porcentaje = models.DecimalField(max_digits=5, decimal_places=2)
    fecha_inicio = models.DateField()
    fecha_fin = models.DateField()
    estado = models.BooleanField(default=True)
    class Meta:
        db_table = 'promocion'


class Cancelacion(models.Model):
    id_Reserva = models.OneToOneField("reserva", on_delete=models.CASCADE, db_column="id_Reserva")
    fecha = models.DateTimeField()
    motivo = models.TextField()
    monto_penalizacion = models.DecimalField(max_digits=10, decimal_places=2)
    class Meta:
        db_table = 'cancelacion'


class Sitio_turistico(models.Model):
    id_Municipio = models.ForeignKey("Municipio", on_delete=models.CASCADE, db_column="id_Municipio")
    nombre = models.CharField(max_length=150)
    descripcion = models.TextField(null=True, blank=True)
    ubicacion = models.CharField(max_length=255, null=True, blank=True)
    imagen = models.ImageField(
        upload_to='Sitio_turistico/',
        null=True,
        blank=True,
        verbose_name="Foto del Sitio Turistico"
    )
    class Meta:
        db_table = 'sitio_turistico'