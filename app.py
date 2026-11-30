import os
from datetime import date
from io import BytesIO
from xml.sax.saxutils import escape
from flask import Flask, jsonify, render_template, request, redirect, url_for, flash, session, send_file
from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import RealDictCursor
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

load_dotenv()

IS_VERCEL = os.getenv("VERCEL") == "1"
DATABASE_URL = os.getenv("DATABASE_URL")
SECRET_KEY = os.getenv("FLASK_SECRET_KEY")

if IS_VERCEL and not DATABASE_URL:
    raise RuntimeError("Configure DATABASE_URL en las variables de entorno de Vercel.")
if IS_VERCEL and not SECRET_KEY:
    raise RuntimeError("Configure FLASK_SECRET_KEY en las variables de entorno de Vercel.")
if not SECRET_KEY:
    SECRET_KEY = "local-development-only-change-before-deploy"

app = Flask(__name__, static_folder=None if IS_VERCEL else "static")
app.config.update(
    SECRET_KEY=SECRET_KEY,
    SESSION_COOKIE_SECURE=IS_VERCEL and os.getenv("VERCEL_ENV") != "development",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

if IS_VERCEL:
    app.add_url_rule("/static/<path:filename>", endpoint="static", build_only=True)

# ==========================================
# CONFIGURACIÓN Y CONEXIÓN A POSTGRESQL
# ==========================================
DB_CONFIG = {
    "dbname": os.getenv("DB_NAME", "scc_db"),
    "user": os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", ""),
    "host": os.getenv("DB_HOST", "localhost"),
    "port": os.getenv("DB_PORT", "5432")
}

def get_db_connection():
    try:
        connection_options = {
            "cursor_factory": RealDictCursor,
            "connect_timeout": 10,
        }
        if DATABASE_URL:
            conn = psycopg2.connect(
                DATABASE_URL,
                sslmode="require",
                **connection_options,
            )
        else:
            conn = psycopg2.connect(**DB_CONFIG, **connection_options)
        return conn
    except Exception as e:
        print(f"Error de conexión a PostgreSQL: {e}")
        return None

def ensure_turnos_pendientes_table(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS public.turnos_pendientes (
            id_turno BIGINT PRIMARY KEY,
            id_usuario BIGINT NOT NULL,
            id_platillos BIGINT,
            cerrado BOOLEAN NOT NULL DEFAULT FALSE
        )
        """
    )

def ensure_turno_compartido_table(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS public.turno_compartido (
            id SMALLINT PRIMARY KEY CHECK (id = 1),
            id_turno BIGINT REFERENCES public.turnos(id_turno),
            version BIGINT NOT NULL DEFAULT 0
        )
        """
    )
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'turno_compartido'
              AND column_name = 'version'
        ) AS existe
        """
    )
    if not cursor.fetchone()['existe']:
        cursor.execute(
            """
            ALTER TABLE public.turno_compartido
            ADD COLUMN IF NOT EXISTS version BIGINT NOT NULL DEFAULT 0
            """
        )
    cursor.execute(
        """
        INSERT INTO public.turno_compartido (id, id_turno)
        SELECT 1, (
            SELECT id_turno
            FROM public.turnos_pendientes
            WHERE cerrado = FALSE
            ORDER BY id_turno DESC
            LIMIT 1
        )
        ON CONFLICT (id) DO NOTHING
        """
    )

def obtener_turno_compartido(cursor, bloquear=False):
    query = """
        SELECT t.id_turno, t.turno, tp.id_platillos, tc.version
        FROM public.turno_compartido tc
        JOIN public.turnos_pendientes tp ON tp.id_turno = tc.id_turno
        JOIN public.turnos t ON t.id_turno = tc.id_turno
        WHERE tc.id = 1 AND tp.cerrado = FALSE
    """
    if bloquear:
        query += " FOR UPDATE OF tc, tp"
    cursor.execute(query)
    return cursor.fetchone()

def sincronizar_turno_compartido():
    conn = get_db_connection()
    if not conn:
        return False

    try:
        with conn.cursor() as cursor:
            ensure_turnos_pendientes_table(cursor)
            ensure_turno_compartido_table(cursor)
            cursor.execute(
                """
                SELECT
                    CASE
                        WHEN tp.id_turno IS NOT NULL AND t.id_turno IS NOT NULL
                        THEN tc.id_turno
                    END AS id_turno,
                    CASE
                        WHEN tp.id_turno IS NOT NULL AND t.id_turno IS NOT NULL
                        THEN t.turno
                    END AS turno,
                    CASE
                        WHEN tp.id_turno IS NOT NULL AND t.id_turno IS NOT NULL
                        THEN tp.id_platillos
                    END AS id_platillos,
                    tc.version
                FROM public.turno_compartido tc
                LEFT JOIN public.turnos_pendientes tp
                  ON tp.id_turno = tc.id_turno AND tp.cerrado = FALSE
                LEFT JOIN public.turnos t ON t.id_turno = tc.id_turno
                WHERE tc.id = 1
                """
            )
            estado = cursor.fetchone()
            if not estado:
                raise psycopg2.Error("No se encontró el estado del turno compartido.")
        conn.commit()
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al sincronizar el turno compartido en PostgreSQL")
        return False
    finally:
        conn.close()

    if estado['id_turno']:
        session['turno_id'] = estado['id_turno']
        session['turno_nombre'] = estado['turno']
        if estado['id_platillos']:
            session['platillo_id'] = estado['id_platillos']
        else:
            session.pop('platillo_id', None)
    else:
        session.pop('turno_id', None)
        session.pop('turno_nombre', None)
        session.pop('platillo_id', None)
    session['turno_version'] = estado['version']
    return True

def incrementar_version_turno(cursor, id_turno):
    cursor.execute(
        """
        UPDATE public.turno_compartido
        SET version = version + 1
        WHERE id = 1 AND id_turno = %s
        """,
        (id_turno,),
    )
    if cursor.rowcount != 1:
        raise psycopg2.Error("El turno compartido ya no está activo.")

def ensure_platillos_nombre_modificado_column(cursor):
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'platillos'
              AND column_name = 'nombre_modificado'
        ) AS existe
        """
    )
    if not cursor.fetchone()['existe']:
        cursor.execute(
            """
            ALTER TABLE public.platillos
            ADD COLUMN IF NOT EXISTS nombre_modificado BOOLEAN NOT NULL DEFAULT FALSE
            """
        )

def ensure_alumnos_turno_column(cursor):
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'alumnos'
              AND column_name = 'id_turno'
        ) AS existe
        """
    )
    if not cursor.fetchone()['existe']:
        cursor.execute(
            """
            ALTER TABLE public.alumnos
            ADD COLUMN id_turno BIGINT
            """
        )

    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM pg_constraint
            WHERE contype = 'f'
              AND conrelid = 'public.alumnos'::regclass
              AND confrelid = 'public.turnos'::regclass
              AND conkey = ARRAY[
                  (
                      SELECT attnum
                      FROM pg_attribute
                      WHERE attrelid = 'public.alumnos'::regclass
                        AND attname = 'id_turno'
                        AND NOT attisdropped
                  )
              ]::smallint[]
              AND confkey = ARRAY[
                  (
                      SELECT attnum
                      FROM pg_attribute
                      WHERE attrelid = 'public.turnos'::regclass
                        AND attname = 'id_turno'
                        AND NOT attisdropped
                  )
              ]::smallint[]
        ) AS existe
        """
    )
    if not cursor.fetchone()['existe']:
        cursor.execute(
            """
            ALTER TABLE public.alumnos
            ADD CONSTRAINT fk_alumnos_id_turno
            FOREIGN KEY (id_turno) REFERENCES public.turnos(id_turno)
            """
        )

def ensure_alumnos_eliminado_column(cursor):
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'alumnos'
              AND column_name = 'eliminado'
        ) AS existe
        """
    )
    if not cursor.fetchone()['existe']:
        cursor.execute(
            """
            ALTER TABLE public.alumnos
            ADD COLUMN eliminado BOOLEAN NOT NULL DEFAULT FALSE
            """
        )

# Middleware para proteger rutas
def login_required(f):
    from functools import wraps
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'usuario_id' not in session:
            flash("Por favor inicia sesión para acceder.", "warning")
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    from functools import wraps
    @wraps(f)
    @login_required
    def decorated_function(*args, **kwargs):
        rol = str(session.get('usuario_rol', '')).strip().lower()
        if rol not in {'admin', 'administrador'}:
            flash("Esta opción solo está disponible para administradores.", "danger")
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated_function

@app.before_request
def require_setup_for_authenticated_user():
    if 'usuario_id' not in session:
        return None

    endpoint = request.endpoint
    if endpoint not in {'login', 'logout', 'static'} and not sincronizar_turno_compartido():
        return "No se pudo verificar el turno compartido. Intenta de nuevo.", 503

    rutas_comunes = {
        'login',
        'logout',
        'dashboard',
        'estado_turno_compartido',
        'static',
        'reportes',
        'exportar_reportes_pdf',
    }
    if endpoint in rutas_comunes:
        return None

    if not session.get('turno_id'):
        if endpoint != 'agregar_turno':
            flash("Registra un turno antes de realizar otras acciones.", "warning")
            return redirect(url_for('dashboard'))
        return None

    if not session.get('platillo_id') and endpoint not in {
        'agregar_platillo',
        'reportes',
        'exportar_reportes_pdf',
    }:
        flash("Registra un platillo antes de realizar otras acciones.", "warning")
        return redirect(url_for('dashboard'))
    return None

# ==========================================
# AUTENTICACIÓN Y ACCESO (CON PGCRYPTO)
# ==========================================

@app.route('/', methods=['GET', 'POST'])
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        correo = request.form.get('correo', '').strip()
        password = request.form.get('password')
        solicitud_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

        def responder_error(mensaje, categoria):
            if solicitud_ajax:
                return jsonify(success=False, message=mensaje, category=categoria)
            flash(mensaje, categoria)
            return render_template('login.html', correo=correo)

        if not correo or not password:
            return responder_error("Ingrese su correo y contraseña.", "warning")

        conn = get_db_connection()
        if not conn:
            return responder_error(
                "No se pudo conectar con la base de datos. Intente más tarde.",
                "danger",
            )

        query = """
            SELECT * FROM public.usuarios 
            WHERE correo = %s 
            AND "contraseña" = crypt(%s, "contraseña");
        """
        try:
            with conn.cursor() as cursor:
                cursor.execute(query, (correo, password))
                usuario = cursor.fetchone()
        except psycopg2.Error:
            app.logger.exception("Error al validar las credenciales en PostgreSQL")
            return responder_error(
                "No se pudieron validar las credenciales. Revise la configuración de la base de datos.",
                "danger",
            )
        finally:
            conn.close()

        if not usuario:
            return responder_error("Correo o contraseña incorrectos.", "danger")

        if not usuario['rol']:
            return responder_error("La cuenta no tiene un rol válido asignado.", "danger")

        session.clear()
        session['usuario_id'] = usuario['id_usuario']
        session['usuario_nombre'] = f"{usuario['nombre']} {usuario['apellido_paterno'] or ''}".strip()
        session['usuario_rol'] = usuario['rol']
        if solicitud_ajax:
            return jsonify(success=True, redirect_url=url_for('dashboard'))
        return redirect(url_for('dashboard'))

    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    flash("Has cerrado sesión.", "success")
    return redirect(url_for('login'))

# ==========================================
# RUTAS DE LA PLATAFORMA (PROTEGIDAS)
# ==========================================

@app.route('/dashboard')
@login_required
def dashboard():
    rol = str(session.get('usuario_rol', '')).strip().lower()
    es_admin = rol in {'admin', 'administrador'}
    turno_activo = bool(session.get('turno_id'))
    estadisticas_turno = None

    if turno_activo and session.get('platillo_id'):
        conn = get_db_connection()
        if not conn:
            flash("No se pudieron cargar los contadores del turno.", "danger")
        else:
            try:
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT COALESCE(p.platos_preparados, 0) AS platos_preparados,
                               COUNT(r.id_reporte) AS alumnos_ingresados,
                               COALESCE(
                                   SUM(COALESCE(a.numero_platillos, 0)),
                                   0
                               ) AS platillos_consumidos
                        FROM public.platillos p
                        LEFT JOIN public.reportes r
                          ON r.id_platillos = p.id_platillos
                         AND r.id_turno = p.id_turno
                        LEFT JOIN public.alumnos a ON a.matricula = r.matricula
                        WHERE p.id_platillos = %s AND p.id_turno = %s
                        GROUP BY p.platos_preparados
                        """,
                        (session['platillo_id'], session['turno_id']),
                    )
                    estadisticas_turno = cursor.fetchone()
                if estadisticas_turno:
                    estadisticas_turno['platillos_restantes'] = max(
                        0,
                        estadisticas_turno['platos_preparados']
                        - estadisticas_turno['platillos_consumidos'],
                    )
                else:
                    app.logger.error(
                        "No se encontraron estadísticas para el platillo %s del turno %s",
                        session['platillo_id'],
                        session['turno_id'],
                    )
                    flash("No se pudieron cargar los contadores del turno.", "danger")
            except psycopg2.Error:
                app.logger.exception("Error al consultar los contadores del turno en PostgreSQL")
                flash("No se pudieron cargar los contadores del turno.", "danger")
            finally:
                conn.close()

    return render_template(
        'dashboard.html',
        es_admin=es_admin,
        turno_activo=turno_activo,
        turno_nombre=session.get('turno_nombre'),
        platillo_activo=bool(session.get('platillo_id')),
        estadisticas_turno=estadisticas_turno,
    )

@app.route('/turno/estado')
@login_required
def estado_turno_compartido():
    return jsonify(
        turno_id=session.get('turno_id'),
        platillo_id=session.get('platillo_id'),
        version=session.get('turno_version', 0),
    )

@app.route('/turnos/<int:id_turno>/reanudar', methods=['POST'])
@login_required
def reanudar_turno(id_turno):
    flash("El turno compartido se carga automáticamente para todos los usuarios.", "info")
    return redirect(url_for('dashboard'))

@app.route('/cerrar_turno', methods=['POST'])
@login_required
def cerrar_turno():
    id_turno = session.get('turno_id')
    if not id_turno:
        flash("No hay un turno abierto para cerrar.", "warning")
        return redirect(url_for('dashboard'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('dashboard'))

    try:
        with conn.cursor() as cursor:
            ensure_turnos_pendientes_table(cursor)
            ensure_turno_compartido_table(cursor)
            turno = obtener_turno_compartido(cursor, bloquear=True)
            if not turno or turno['id_turno'] != id_turno:
                conn.rollback()
                flash("No se pudo cerrar el turno porque ya no está abierto.", "warning")
                return redirect(url_for('dashboard'))

            cursor.execute(
                """
                UPDATE public.turnos_pendientes
                SET cerrado = TRUE
                WHERE id_turno = %s AND cerrado = FALSE
                """,
                (id_turno,),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                flash("No se pudo cerrar el turno porque ya no está abierto.", "warning")
                return redirect(url_for('dashboard'))
            cursor.execute(
                """
                UPDATE public.turno_compartido
                SET id_turno = NULL, version = version + 1
                WHERE id = 1 AND id_turno = %s
                """,
                (id_turno,),
            )
        conn.commit()
        session.pop('turno_id', None)
        session.pop('turno_nombre', None)
        session.pop('platillo_id', None)
        flash("Turno cerrado. Los registros guardados se conservaron.", "success")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al cerrar turno en PostgreSQL")
        flash("Ocurrió un error al cerrar el turno.", "danger")
    finally:
        conn.close()

    return redirect(url_for('dashboard'))

@app.route('/agregar_usuario', methods=['POST'])
@admin_required
def agregar_usuario():
    nombre = request.form.get('nombre', '').strip()
    apellido_paterno = request.form.get('apellido_paterno', '').strip()
    apellido_materno = request.form.get('apellido_materno', '').strip()
    correo = request.form.get('correo', '').strip()
    password = request.form.get('password', '')
    rol = request.form.get('rol', '').strip().lower()

    if (
        not nombre
        or not apellido_paterno
        or not apellido_materno
        or not correo
        or '@' not in correo
        or not password
        or len(password) < 8
        or rol not in {'admin', 'usuario'}
    ):
        flash("Complete los datos correctamente. La contraseña debe tener al menos 8 caracteres.", "warning")
        return redirect(url_for('dashboard'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('dashboard'))

    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO public.usuarios
                    (nombre, apellido_paterno, apellido_materno, correo, "contraseña", rol)
                VALUES (%s, %s, %s, %s, crypt(%s, gen_salt('bf')), %s)
                """,
                (nombre, apellido_paterno, apellido_materno, correo, password, rol),
            )
        conn.commit()
        flash("El usuario se agregó correctamente.", "success")
    except psycopg2.IntegrityError:
        conn.rollback()
        app.logger.exception("No se pudo agregar el usuario por una restricción de la base de datos")
        flash("No se pudo agregar el usuario. Verifique que el correo no esté registrado.", "danger")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al agregar usuario en PostgreSQL")
        flash("Ocurrió un error al guardar el usuario.", "danger")
    finally:
        conn.close()

    return redirect(url_for('dashboard'))

@app.route('/agregar_alumno', methods=['POST'])
@login_required
def agregar_alumno():
    campos = {
        'matricula': request.form.get('matricula', '').strip(),
        'nombre': request.form.get('nombre', '').strip(),
        'apellido_paterno': request.form.get('apellido_paterno', '').strip(),
        'apellido_materno': request.form.get('apellido_materno', '').strip(),
        'sexo': request.form.get('sexo', '').strip(),
        'colonia': request.form.get('colonia', '').strip(),
        'alcaldia': request.form.get('alcaldia', '').strip(),
        'numero_platillos': request.form.get('numero_platillos', '').strip(),
    }

    if (
        not all(campos.values())
        or not campos['matricula'].isdigit()
        or not campos['numero_platillos'].isdigit()
        or campos['sexo'] not in {'MUJER', 'HOMBRE'}
        or int(campos['matricula']) < 1
        or int(campos['matricula']) > 2147483647
        or int(campos['numero_platillos']) > 2147483647
        or len(campos['nombre']) > 20
        or len(campos['apellido_paterno']) > 20
        or len(campos['apellido_materno']) > 20
        or len(campos['sexo']) > 15
        or len(campos['colonia']) > 30
        or len(campos['alcaldia']) > 30
    ):
        flash("Complete todos los campos del alumno con valores válidos.", "warning")
        return redirect(url_for('dashboard'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('dashboard'))

    try:
        with conn.cursor() as cursor:
            ensure_turnos_pendientes_table(cursor)
            ensure_turno_compartido_table(cursor)
            turno_compartido = obtener_turno_compartido(cursor, bloquear=True)
            if (
                not turno_compartido
                or turno_compartido['id_turno'] != session.get('turno_id')
                or not turno_compartido['id_platillos']
            ):
                conn.rollback()
                flash("El turno compartido ya no está disponible o falta registrar el platillo.", "warning")
                return redirect(url_for('dashboard'))

            ensure_alumnos_turno_column(cursor)
            ensure_alumnos_eliminado_column(cursor)
            cursor.execute(
                """
                INSERT INTO public.alumnos
                    (matricula, nombre, apellido_paterno, apellido_materno, sexo,
                     colonia, alcaldia, numero_platillos, id_usuario, id_turno)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    int(campos['matricula']),
                    campos['nombre'],
                    campos['apellido_paterno'],
                    campos['apellido_materno'],
                    campos['sexo'],
                    campos['colonia'],
                    campos['alcaldia'],
                    int(campos['numero_platillos']),
                    session['usuario_id'],
                    turno_compartido['id_turno'],
                ),
            )
            cursor.execute(
                """
                INSERT INTO public.reportes
                    (id_platillos, id_turno, matricula, id_usuario)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    turno_compartido['id_platillos'],
                    turno_compartido['id_turno'],
                    int(campos['matricula']),
                    session['usuario_id'],
                ),
            )
            incrementar_version_turno(cursor, turno_compartido['id_turno'])
        conn.commit()
        flash("El alumno se agregó y su reporte se registró correctamente.", "success")
    except psycopg2.IntegrityError:
        conn.rollback()
        app.logger.exception("No se pudo agregar el alumno por una restricción de la base de datos")
        flash("No se pudo agregar el alumno. Verifique que la matrícula no esté registrada.", "danger")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al agregar alumno en PostgreSQL")
        flash("Ocurrió un error al guardar el alumno.", "danger")
    finally:
        conn.close()

    return redirect(url_for('dashboard'))

@app.route('/agregar_platillo', methods=['POST'])
@login_required
def agregar_platillo():
    nombre_platillo = request.form.get('nombre_platillo', '').strip()
    descripcion = request.form.get('descripcion', '').strip()
    platos_preparados = request.form.get('platos_preparados', '').strip()

    if (
        not nombre_platillo
        or not descripcion
        or not platos_preparados.isdigit()
        or int(platos_preparados) > 2147483647
        or len(nombre_platillo) > 35
        or len(descripcion) > 75
    ):
        flash("Complete todos los campos del platillo con valores válidos.", "warning")
        return redirect(url_for('dashboard'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('dashboard'))

    try:
        with conn.cursor() as cursor:
            ensure_turnos_pendientes_table(cursor)
            ensure_turno_compartido_table(cursor)
            turno_compartido = obtener_turno_compartido(cursor, bloquear=True)
            if (
                not turno_compartido
                or turno_compartido['id_turno'] != session.get('turno_id')
            ):
                conn.rollback()
                flash("El turno compartido ya no está abierto.", "warning")
                return redirect(url_for('dashboard'))
            if turno_compartido['id_platillos']:
                conn.rollback()
                flash("Ya hay un platillo registrado para el turno compartido.", "warning")
                return redirect(url_for('dashboard'))

            cursor.execute(
                """
                INSERT INTO public.platillos
                    (nombre_platillo, descripcion, platos_preparados, id_usuario, id_turno)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id_platillos
                """,
                (
                    nombre_platillo,
                    descripcion,
                    int(platos_preparados),
                    session['usuario_id'],
                    turno_compartido['id_turno'],
                ),
            )
            platillo_registrado = cursor.fetchone()
            cursor.execute(
                """
                UPDATE public.turnos_pendientes
                SET id_platillos = %s
                WHERE id_turno = %s AND cerrado = FALSE
                """,
                (platillo_registrado['id_platillos'], turno_compartido['id_turno']),
            )
            if cursor.rowcount != 1:
                raise psycopg2.Error("El turno compartido ya no está abierto.")
            incrementar_version_turno(cursor, turno_compartido['id_turno'])
        conn.commit()
        session['platillo_id'] = platillo_registrado['id_platillos']
        flash("El platillo se agregó correctamente.", "success")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al agregar platillo en PostgreSQL")
        flash("Ocurrió un error al guardar el platillo.", "danger")
    finally:
        conn.close()

    return redirect(url_for('dashboard'))

@app.route('/registrar_entrada', methods=['POST'])
@login_required
def registrar_entrada():
    matricula_input = request.form.get('matricula')
    
    if not matricula_input or not matricula_input.isdigit():
        flash("Ingrese una matrícula válida (número entero).", "warning")
        return redirect(url_for('dashboard'))
        
    matricula = int(matricula_input)
    conn = get_db_connection()
    
    if not conn:
        flash("Error de conexión con la base de datos.", "danger")
        return redirect(url_for('dashboard'))
        
    try:
        with conn.cursor() as cursor:
            ensure_turnos_pendientes_table(cursor)
            ensure_turno_compartido_table(cursor)
            turno_compartido = obtener_turno_compartido(cursor, bloquear=True)
            if (
                not turno_compartido
                or turno_compartido['id_turno'] != session.get('turno_id')
                or not turno_compartido['id_platillos']
            ):
                conn.rollback()
                flash("El turno compartido ya no está disponible o falta registrar el platillo.", "warning")
                return redirect(url_for('dashboard'))

            ensure_alumnos_eliminado_column(cursor)
            cursor.execute(
                """
                SELECT *
                FROM public.alumnos
                WHERE matricula = %s AND COALESCE(eliminado, FALSE) = FALSE
                """,
                (matricula,),
            )
            alumno = cursor.fetchone()

            if not alumno:
                conn.rollback()
                flash(f"La matrícula {matricula} no pertenece a ningún alumno registrado.", "danger")
                return redirect(url_for('dashboard'))

            cursor.execute(
                """
                INSERT INTO public.reportes (id_platillos, id_turno, matricula, id_usuario)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    turno_compartido['id_platillos'],
                    turno_compartido['id_turno'],
                    matricula,
                    session['usuario_id'],
                ),
            )
            incrementar_version_turno(cursor, turno_compartido['id_turno'])
        conn.commit()
        nombre_completo = f"{alumno['nombre']} {alumno['apellido_paterno'] or ''}".strip()
        flash(f"Entrada registrada para el alumno: {nombre_completo} (Matrícula: {matricula})", "success")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al registrar entrada en PostgreSQL")
        flash("Ocurrió un error al registrar la entrada.", "danger")
    finally:
        conn.close()

    return redirect(url_for('dashboard'))

@app.route('/alumnos')
@login_required
def alumnos():
    conn = get_db_connection()
    lista_alumnos = []
    if conn:
        try:
            with conn.cursor() as cursor:
                ensure_alumnos_turno_column(cursor)
                ensure_alumnos_eliminado_column(cursor)
                ensure_turnos_pendientes_table(cursor)
                cursor.execute(
                    """
                    SELECT a.*,
                           EXISTS (
                               SELECT 1
                               FROM public.turnos_pendientes tp
                               JOIN public.turno_compartido tc
                                 ON tc.id = 1 AND tc.id_turno = tp.id_turno
                               WHERE tp.id_turno = a.id_turno
                                 AND tp.id_turno = %s
                                 AND tp.cerrado = FALSE
                           ) AS puede_editar
                    FROM public.alumnos a
                    WHERE COALESCE(a.eliminado, FALSE) = FALSE
                    ORDER BY
                        CASE WHEN a.id_turno = %s THEN 0 ELSE 1 END,
                        a.id_turno DESC NULLS LAST,
                        a.matricula ASC
                    """,
                    (session['turno_id'], session['turno_id']),
                )
                lista_alumnos = cursor.fetchall()
            conn.commit()
        except psycopg2.Error:
            conn.rollback()
            app.logger.exception("Error al consultar alumnos en PostgreSQL")
            flash("No se pudieron cargar los alumnos.", "danger")
        finally:
            conn.close()
    return render_template('alumnos.html', alumnos=lista_alumnos)

@app.route('/alumnos/<int:matricula>/editar', methods=['POST'])
@login_required
def editar_alumno(matricula):
    campos = {
        'nombre': request.form.get('nombre', '').strip(),
        'apellido_paterno': request.form.get('apellido_paterno', '').strip(),
        'apellido_materno': request.form.get('apellido_materno', '').strip(),
        'sexo': request.form.get('sexo', '').strip(),
        'colonia': request.form.get('colonia', '').strip(),
        'alcaldia': request.form.get('alcaldia', '').strip(),
        'numero_platillos': request.form.get('numero_platillos', '').strip(),
    }

    if (
        not all(campos.values())
        or not campos['numero_platillos'].isdigit()
        or campos['sexo'] not in {'MUJER', 'HOMBRE'}
        or int(campos['numero_platillos']) > 2147483647
        or len(campos['nombre']) > 20
        or len(campos['apellido_paterno']) > 20
        or len(campos['apellido_materno']) > 20
        or len(campos['colonia']) > 30
        or len(campos['alcaldia']) > 30
    ):
        flash("Complete los datos del alumno con valores válidos.", "warning")
        return redirect(url_for('alumnos'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('alumnos'))

    try:
        with conn.cursor() as cursor:
            ensure_alumnos_turno_column(cursor)
            ensure_alumnos_eliminado_column(cursor)
            ensure_turnos_pendientes_table(cursor)
            cursor.execute(
                """
                SELECT a.matricula
                FROM public.alumnos a
                JOIN public.turnos_pendientes tp ON tp.id_turno = a.id_turno
                JOIN public.turno_compartido tc
                  ON tc.id = 1 AND tc.id_turno = tp.id_turno
                WHERE a.matricula = %s
                  AND a.id_turno = %s
                  AND COALESCE(a.eliminado, FALSE) = FALSE
                  AND tp.cerrado = FALSE
                FOR UPDATE OF a, tp, tc
                """,
                (matricula, session['turno_id']),
            )
            if not cursor.fetchone():
                conn.rollback()
                flash("Solo puedes editar alumnos registrados en el turno abierto actual.", "warning")
                return redirect(url_for('alumnos'))

            cursor.execute(
                """
                UPDATE public.alumnos
                SET nombre = %s, apellido_paterno = %s, apellido_materno = %s,
                    sexo = %s, colonia = %s, alcaldia = %s, numero_platillos = %s
                WHERE matricula = %s AND id_turno = %s
                """,
                (
                    campos['nombre'],
                    campos['apellido_paterno'],
                    campos['apellido_materno'],
                    campos['sexo'],
                    campos['colonia'],
                    campos['alcaldia'],
                    int(campos['numero_platillos']),
                    matricula,
                    session['turno_id'],
                ),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                flash("El alumno ya no pertenece al turno abierto y no se puede editar.", "warning")
                return redirect(url_for('alumnos'))
            incrementar_version_turno(cursor, session['turno_id'])
        conn.commit()
        flash("Los datos del alumno se actualizaron correctamente.", "success")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al actualizar alumno en PostgreSQL")
        flash("Ocurrió un error al actualizar el alumno.", "danger")
    finally:
        conn.close()

    return redirect(url_for('alumnos'))

@app.route('/alumnos/<int:matricula>/eliminar', methods=['POST'])
@login_required
def eliminar_alumno(matricula):
    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('alumnos'))

    try:
        with conn.cursor() as cursor:
            ensure_alumnos_turno_column(cursor)
            ensure_alumnos_eliminado_column(cursor)
            ensure_turnos_pendientes_table(cursor)
            cursor.execute(
                """
                SELECT a.matricula
                FROM public.alumnos a
                JOIN public.turnos_pendientes tp ON tp.id_turno = a.id_turno
                JOIN public.turno_compartido tc
                  ON tc.id = 1 AND tc.id_turno = tp.id_turno
                WHERE a.matricula = %s
                  AND a.id_turno = %s
                  AND COALESCE(a.eliminado, FALSE) = FALSE
                  AND tp.cerrado = FALSE
                FOR UPDATE OF a, tp, tc
                """,
                (matricula, session['turno_id']),
            )
            if not cursor.fetchone():
                conn.rollback()
                flash("Solo puedes eliminar alumnos registrados en el turno abierto actual.", "warning")
                return redirect(url_for('alumnos'))

            cursor.execute(
                """
                UPDATE public.alumnos
                SET eliminado = TRUE
                WHERE matricula = %s AND id_turno = %s
                  AND COALESCE(eliminado, FALSE) = FALSE
                """,
                (matricula, session['turno_id']),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                flash("El alumno ya no pertenece al turno abierto y no se puede eliminar.", "warning")
                return redirect(url_for('alumnos'))
            incrementar_version_turno(cursor, session['turno_id'])
        conn.commit()
        flash("El alumno se marcó como eliminado y sus reportes se conservaron.", "success")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al eliminar alumno en PostgreSQL")
        flash("Ocurrió un error al eliminar el alumno y sus reportes.", "danger")
    finally:
        conn.close()

    return redirect(url_for('alumnos'))

@app.route('/platillos')
@login_required
def platillos():
    conn = get_db_connection()
    lista_platillos = []
    if conn:
        try:
            with conn.cursor() as cursor:
                ensure_turnos_pendientes_table(cursor)
                cursor.execute(
                    """
                    SELECT p.*,
                           EXISTS (
                               SELECT 1
                               FROM public.turnos_pendientes tp
                               JOIN public.turno_compartido tc
                                 ON tc.id = 1 AND tc.id_turno = tp.id_turno
                               WHERE tp.id_turno = p.id_turno
                                 AND tp.id_turno = %s
                                 AND tp.cerrado = FALSE
                           ) AS puede_editar
                    FROM public.platillos p
                    ORDER BY p.id_platillos DESC
                    """,
                    (session['turno_id'],),
                )
                lista_platillos = cursor.fetchall()
            conn.commit()
        except psycopg2.Error:
            conn.rollback()
            app.logger.exception("Error al consultar platillos en PostgreSQL")
            flash("No se pudieron cargar los platillos.", "danger")
        finally:
            conn.close()
    return render_template('platillos.html', platillos=lista_platillos)

@app.route('/platillos/<int:id_platillo>/editar', methods=['POST'])
@login_required
def editar_platillo(id_platillo):
    nombre_platillo = request.form.get('nombre_platillo', '').strip()
    descripcion = request.form.get('descripcion', '').strip()
    platos_preparados = request.form.get('platos_preparados', '').strip()

    if (
        not nombre_platillo
        or not descripcion
        or not platos_preparados.isdigit()
        or int(platos_preparados) > 2147483647
        or len(nombre_platillo) > 35
        or len(descripcion) > 75
    ):
        flash("Complete todos los campos del platillo con valores válidos.", "warning")
        return redirect(url_for('platillos'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('platillos'))

    try:
        with conn.cursor() as cursor:
            ensure_platillos_nombre_modificado_column(cursor)
            cursor.execute(
                """
                SELECT tp.id_turno
                FROM public.platillos p
                JOIN public.turnos_pendientes tp ON tp.id_turno = p.id_turno
                JOIN public.turno_compartido tc
                  ON tc.id = 1 AND tc.id_turno = tp.id_turno
                WHERE p.id_platillos = %s
                  AND p.id_turno = %s
                  AND tp.cerrado = FALSE
                FOR UPDATE OF tp, tc
                """,
                (id_platillo, session['turno_id']),
            )
            if not cursor.fetchone():
                conn.rollback()
                flash("Solo puedes editar platillos del turno que está abierto actualmente.", "warning")
                return redirect(url_for('platillos'))

            cursor.execute(
                """
                UPDATE public.platillos
                SET nombre_modificado = nombre_modificado OR nombre_platillo <> %s,
                    nombre_platillo = %s,
                    descripcion = %s,
                    platos_preparados = %s
                WHERE id_platillos = %s AND id_turno = %s
                """,
                (
                    nombre_platillo,
                    nombre_platillo,
                    descripcion,
                    int(platos_preparados),
                    id_platillo,
                    session['turno_id'],
                ),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                flash("El platillo ya no pertenece al turno abierto y no se puede editar.", "warning")
                return redirect(url_for('platillos'))
            incrementar_version_turno(cursor, session['turno_id'])
        conn.commit()
        flash("El platillo se actualizó correctamente.", "success")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al actualizar platillo en PostgreSQL")
        flash("Ocurrió un error al actualizar el platillo.", "danger")
    finally:
        conn.close()

    return redirect(url_for('platillos'))

@app.route('/turnos')
@login_required
def turnos():
    conn = get_db_connection()
    lista_turnos = []
    if conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM public.turnos ORDER BY id_turno DESC;")
        lista_turnos = cursor.fetchall()
        cursor.close()
        conn.close()
    return render_template('turnos.html', turnos=lista_turnos)

@app.route('/agregar_turno', methods=['POST'])
@login_required
def agregar_turno():
    if session.get('turno_id'):
        flash("Ya hay un turno abierto y está disponible para todos los usuarios.", "info")
        return redirect(url_for('dashboard'))

    turno = request.form.get('turno', '').strip()
    if turno not in {'Matutino', 'Vespertino'}:
        flash("Seleccione un turno válido.", "warning")
        return redirect(url_for('dashboard'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('dashboard'))

    try:
        with conn.cursor() as cursor:
            ensure_turnos_pendientes_table(cursor)
            ensure_turno_compartido_table(cursor)
            cursor.execute(
                "SELECT id_turno FROM public.turno_compartido WHERE id = 1 FOR UPDATE"
            )
            estado_compartido = cursor.fetchone()
            turno_existente = obtener_turno_compartido(cursor)
            if estado_compartido['id_turno'] and turno_existente:
                conn.commit()
                session['turno_id'] = turno_existente['id_turno']
                session['turno_nombre'] = turno_existente['turno']
                if turno_existente['id_platillos']:
                    session['platillo_id'] = turno_existente['id_platillos']
                else:
                    session.pop('platillo_id', None)
                flash("Ya había un turno abierto. Ahora estás usando el turno compartido.", "success")
                return redirect(url_for('dashboard'))
            if estado_compartido['id_turno']:
                cursor.execute(
                    "UPDATE public.turno_compartido SET id_turno = NULL WHERE id = 1"
                )

            cursor.execute(
                """
                INSERT INTO public.turnos (turno, id_usuario)
                VALUES (%s, %s)
                RETURNING id_turno
                """,
                (turno, session['usuario_id']),
            )
            turno_registrado = cursor.fetchone()
            cursor.execute(
                """
                INSERT INTO public.turnos_pendientes (id_turno, id_usuario)
                VALUES (%s, %s)
                """,
                (turno_registrado['id_turno'], session['usuario_id']),
            )
            cursor.execute(
                """
                UPDATE public.turno_compartido
                SET id_turno = %s, version = version + 1
                WHERE id = 1
                """,
                (turno_registrado['id_turno'],),
            )
        conn.commit()
        session['turno_id'] = turno_registrado['id_turno']
        session['turno_nombre'] = turno
        flash("El turno se guardó y ahora está disponible para todos los usuarios.", "success")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al agregar turno en PostgreSQL")
        flash("Ocurrió un error al guardar el turno.", "danger")
    finally:
        conn.close()

    return redirect(url_for('dashboard'))

def obtener_filtros_reportes(args):
    turno_filtro = args.get('turno', '').strip().lower()
    fecha_filtro = args.get('fecha', '').strip()
    if turno_filtro not in {'', 'matutino', 'vespertino'}:
        raise ValueError("Seleccione un turno válido para filtrar los reportes.")
    if fecha_filtro:
        try:
            fecha_validada = date.fromisoformat(fecha_filtro)
        except ValueError as error:
            raise ValueError("Seleccione una fecha válida para filtrar los reportes.") from error
        if fecha_validada.isoformat() != fecha_filtro:
            raise ValueError("Seleccione una fecha válida para filtrar los reportes.")
    return turno_filtro, fecha_filtro

def consultar_reportes(cursor, turno_filtro, fecha_filtro):
    ensure_platillos_nombre_modificado_column(cursor)
    ensure_alumnos_eliminado_column(cursor)
    query = """
        SELECT r.id_reporte, r.fecha, r.matricula,
               CASE
                   WHEN COALESCE(a.eliminado, FALSE) THEN
                       CONCAT_WS(' ', a.nombre, a.apellido_paterno, a.apellido_materno)
                       || ' (ELIMINADO)'
                   ELSE CONCAT_WS(' ', a.nombre, a.apellido_paterno, a.apellido_materno)
               END AS alumno_nombre,
               COALESCE(a.eliminado, FALSE) AS alumno_eliminado,
               CASE
                   WHEN p.nombre_modificado THEN p.nombre_platillo || '*'
                   ELSE p.nombre_platillo
               END AS platillo_nombre,
               t.turno AS turno_nombre,
               CONCAT_WS(' ', u.nombre, u.apellido_paterno, u.apellido_materno)
                   AS operador_nombre
        FROM public.reportes r
        LEFT JOIN public.alumnos a ON r.matricula = a.matricula
        LEFT JOIN public.platillos p ON p.id_platillos = r.id_platillos
        LEFT JOIN public.turnos t ON t.id_turno = r.id_turno
        LEFT JOIN public.usuarios u ON u.id_usuario = r.id_usuario
    """
    filtros = []
    params = []
    if turno_filtro:
        filtros.append("LOWER(TRIM(t.turno)) = %s")
        params.append(turno_filtro)
    if fecha_filtro:
        filtros.append("r.fecha >= %s::date AND r.fecha < (%s::date + INTERVAL '1 day')")
        params.extend((fecha_filtro, fecha_filtro))
    if filtros:
        query += " WHERE " + " AND ".join(filtros)
    query += " ORDER BY r.id_reporte DESC"
    cursor.execute(query, tuple(params))
    return cursor.fetchall()

def crear_pdf_reportes(reportes, turno_filtro, fecha_filtro):
    buffer = BytesIO()
    page_width, page_height = landscape(letter)
    margin = 14 * mm
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name='ReportCell',
        parent=styles['BodyText'],
        fontName='Helvetica',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#263b32'),
        spaceAfter=0,
    ))
    styles.add(ParagraphStyle(
        name='ReportHeaderCell',
        parent=styles['ReportCell'],
        fontName='Helvetica-Bold',
        textColor=colors.white,
    ))
    styles.add(ParagraphStyle(
        name='ReportSummary',
        parent=styles['BodyText'],
        fontSize=9,
        leading=12,
        textColor=colors.HexColor('#263b32'),
    ))
    styles.add(ParagraphStyle(
        name='ReportEmpty',
        parent=styles['ReportCell'],
        alignment=TA_CENTER,
        fontSize=9,
    ))

    def dibujar_marco(canvas, document):
        canvas.saveState()
        canvas.setFillColor(colors.HexColor('#f4f7f5'))
        canvas.rect(0, 0, page_width, page_height, fill=1, stroke=0)
        canvas.setFillColor(colors.HexColor('#244c3a'))
        canvas.rect(0, page_height - 25 * mm, page_width, 25 * mm, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont('Helvetica-Bold', 17)
        canvas.drawString(margin, page_height - 12 * mm, 'SCC | Reporte de asistencia')
        canvas.setFont('Helvetica', 9)
        canvas.drawRightString(
            page_width - margin,
            page_height - 12 * mm,
            f"Generado el {date.today().strftime('%d/%m/%Y')}",
        )
        canvas.setFillColor(colors.HexColor('#c5a45d'))
        canvas.roundRect(margin, page_height - 28 * mm, 22 * mm, 1.5 * mm, 0.75 * mm, fill=1, stroke=0)
        canvas.setStrokeColor(colors.HexColor('#dce5df'))
        canvas.setLineWidth(0.6)
        canvas.line(margin, 10 * mm, page_width - margin, 10 * mm)
        canvas.setFillColor(colors.HexColor('#65756c'))
        canvas.setFont('Helvetica', 8)
        canvas.drawString(margin, 6 * mm, 'Sistema de Control de Comedor')
        canvas.drawRightString(page_width - margin, 6 * mm, f'Página {document.page}')
        canvas.restoreState()

    turno_texto = {
        'matutino': 'Matutino',
        'vespertino': 'Vespertino',
    }.get(turno_filtro, 'Ambos turnos')
    fecha_texto = date.fromisoformat(fecha_filtro).strftime('%d/%m/%Y') if fecha_filtro else 'Todas las fechas'
    resumen = Table(
        [[
            Paragraph(f'<b>Fecha</b><br/>{escape(fecha_texto)}', styles['ReportSummary']),
            Paragraph(f'<b>Turno</b><br/>{escape(turno_texto)}', styles['ReportSummary']),
            Paragraph(f'<b>Registros</b><br/>{len(reportes)}', styles['ReportSummary']),
        ]],
        colWidths=[(page_width - 2 * margin) / 3] * 3,
    )
    resumen.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.white),
        ('BOX', (0, 0), (-1, -1), 0.6, colors.HexColor('#dce5df')),
        ('INNERGRID', (0, 0), (-1, -1), 0.6, colors.HexColor('#dce5df')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 11),
        ('RIGHTPADDING', (0, 0), (-1, -1), 11),
        ('TOPPADDING', (0, 0), (-1, -1), 9),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 9),
    ]))

    encabezados = [
        'FECHA Y HORA',
        'MATRÍCULA',
        'ALUMNO',
        'NOMBRE DEL PLATILLO',
        'TURNO',
        'OPERADOR',
    ]
    filas = [[Paragraph(titulo, styles['ReportHeaderCell']) for titulo in encabezados]]
    filas_eliminadas = []
    for indice, reporte in enumerate(reportes, start=1):
        fecha_reporte = reporte['fecha'].strftime('%d/%m/%Y %H:%M:%S') if reporte['fecha'] else 'N/A'
        valores = (
            fecha_reporte,
            reporte['matricula'],
            reporte['alumno_nombre'] or 'N/A',
            reporte['platillo_nombre'] or 'N/A',
            reporte['turno_nombre'] or 'N/A',
            reporte['operador_nombre'] or 'N/A',
        )
        filas.append([
            Paragraph(escape(str(valor)), styles['ReportCell'])
            for valor in valores
        ])
        if reporte.get('alumno_eliminado', False):
            filas_eliminadas.append(indice)
    if not reportes:
        filas.append([Paragraph('No hay reportes para los filtros seleccionados.', styles['ReportEmpty'])])

    tabla = Table(
        filas,
        colWidths=[
            29 * mm,
            21 * mm,
            42 * mm,
            47 * mm,
            25 * mm,
            page_width - 2 * margin - 164 * mm,
        ],
        repeatRows=1,
        hAlign='LEFT',
    )
    tabla_estilo = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#244c3a')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 1), (-1, -1), 0.35, colors.HexColor('#dce5df')),
        ('LEFTPADDING', (0, 0), (-1, -1), 7),
        ('RIGHTPADDING', (0, 0), (-1, -1), 7),
        ('TOPPADDING', (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
    ]
    if reportes:
        tabla_estilo.append(('ROWBACKGROUNDS', (0, 1), (-1, -1), [
            colors.white,
            colors.HexColor('#f1f5f2'),
        ]))
        for indice in filas_eliminadas:
            tabla_estilo.extend([
                ('BACKGROUND', (0, indice), (-1, indice), colors.HexColor('#f8d7da')),
                ('TEXTCOLOR', (0, indice), (-1, indice), colors.HexColor('#721c24')),
            ])
    else:
        tabla_estilo.extend([
            ('SPAN', (0, 1), (-1, 1)),
            ('BACKGROUND', (0, 1), (-1, 1), colors.white),
            ('ALIGN', (0, 1), (-1, 1), 'CENTER'),
        ])
    tabla.setStyle(TableStyle(tabla_estilo))

    documento = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        rightMargin=margin,
        leftMargin=margin,
        topMargin=34 * mm,
        bottomMargin=16 * mm,
        title='Reporte de asistencia SCC',
        author='Sistema de Control de Comedor',
    )
    documento.build(
        [resumen, Spacer(1, 8 * mm), tabla],
        onFirstPage=dibujar_marco,
        onLaterPages=dibujar_marco,
    )
    buffer.seek(0)
    return buffer

@app.route('/reportes')
@login_required
def reportes():
    try:
        turno_filtro, fecha_filtro = obtener_filtros_reportes(request.args)
    except ValueError as error:
        flash(str(error), "warning")
        return redirect(url_for('reportes'))

    conn = get_db_connection()
    lista_reportes = []
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return render_template(
            'reportes.html',
            reportes=lista_reportes,
            turno_filtro=turno_filtro,
            fecha_filtro=fecha_filtro,
        )

    try:
        with conn.cursor() as cursor:
            lista_reportes = consultar_reportes(cursor, turno_filtro, fecha_filtro)
        conn.commit()
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al consultar reportes en PostgreSQL")
        flash("No se pudieron cargar los reportes.", "danger")
    finally:
        conn.close()

    return render_template(
        'reportes.html',
        reportes=lista_reportes,
        turno_filtro=turno_filtro,
        fecha_filtro=fecha_filtro,
    )

@app.route('/reportes/exportar-pdf')
@login_required
def exportar_reportes_pdf():
    try:
        turno_filtro, fecha_filtro = obtener_filtros_reportes(request.args)
    except ValueError as error:
        flash(str(error), "warning")
        return redirect(url_for('reportes'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos para exportar el reporte.", "danger")
        return redirect(url_for('reportes', fecha=fecha_filtro, turno=turno_filtro))

    try:
        with conn.cursor() as cursor:
            lista_reportes = consultar_reportes(cursor, turno_filtro, fecha_filtro)
        conn.commit()
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al consultar reportes para exportar el PDF")
        flash("No se pudo generar el PDF de reportes.", "danger")
        return redirect(url_for('reportes', fecha=fecha_filtro, turno=turno_filtro))
    finally:
        conn.close()

    pdf = crear_pdf_reportes(lista_reportes, turno_filtro, fecha_filtro)
    nombre_fecha = fecha_filtro or 'todas-las-fechas'
    nombre_turno = turno_filtro or 'ambos-turnos'
    return send_file(
        pdf,
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f'reporte-asistencia-{nombre_fecha}-{nombre_turno}.pdf',
    )

@app.route('/configuracion')
@admin_required
def configuracion():
    conn = get_db_connection()
    lista_usuarios = []
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return render_template('configuracion.html', usuarios=lista_usuarios)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id_usuario, nombre, apellido_paterno, apellido_materno, correo, rol
                FROM public.usuarios
                ORDER BY id_usuario
                """
            )
            lista_usuarios = cursor.fetchall()
    except psycopg2.Error:
        app.logger.exception("Error al consultar usuarios en PostgreSQL")
        flash("No se pudo cargar la lista de usuarios.", "danger")
    finally:
        conn.close()
    return render_template('configuracion.html', usuarios=lista_usuarios)

@app.route('/usuarios/<int:id_usuario>/editar', methods=['POST'])
@admin_required
def editar_usuario(id_usuario):
    nombre = request.form.get('nombre', '').strip()
    apellido_paterno = request.form.get('apellido_paterno', '').strip()
    apellido_materno = request.form.get('apellido_materno', '').strip()
    correo = request.form.get('correo', '').strip()
    password = request.form.get('password', '')
    rol = request.form.get('rol', '').strip().lower()

    if (
        not nombre
        or not apellido_paterno
        or not apellido_materno
        or not correo
        or '@' not in correo
        or rol not in {'admin', 'usuario'}
        or (password and len(password) < 8)
    ):
        flash("Verifique los datos. Si cambia la contraseña, debe tener al menos 8 caracteres.", "warning")
        return redirect(url_for('configuracion'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('configuracion'))

    try:
        with conn.cursor() as cursor:
            cursor.execute(
                'SELECT id_usuario, rol FROM public.usuarios WHERE id_usuario = %s',
                (id_usuario,),
            )
            usuario_actual = cursor.fetchone()
            if not usuario_actual:
                flash("El usuario que intentas editar ya no existe.", "warning")
                return redirect(url_for('configuracion'))

            rol_actual = str(usuario_actual['rol'] or '').strip().lower()
            es_admin_actual = rol_actual in {'admin', 'administrador'}
            if id_usuario == session['usuario_id'] and es_admin_actual and rol != 'admin':
                flash("No puedes quitarte el rol de administrador de tu propia cuenta.", "danger")
                return redirect(url_for('configuracion'))
            if es_admin_actual and rol != 'admin':
                cursor.execute(
                    """
                    SELECT COUNT(*) AS total
                    FROM public.usuarios
                    WHERE LOWER(TRIM(rol)) IN ('admin', 'administrador')
                    """
                )
                if cursor.fetchone()['total'] <= 1:
                    flash("No se puede quitar el rol del último administrador.", "danger")
                    return redirect(url_for('configuracion'))

            if password:
                cursor.execute(
                    """
                    UPDATE public.usuarios
                    SET nombre = %s, apellido_paterno = %s, apellido_materno = %s,
                        correo = %s, rol = %s, "contraseña" = crypt(%s, gen_salt('bf'))
                    WHERE id_usuario = %s
                    """,
                    (nombre, apellido_paterno, apellido_materno, correo, rol, password, id_usuario),
                )
            else:
                cursor.execute(
                    """
                    UPDATE public.usuarios
                    SET nombre = %s, apellido_paterno = %s, apellido_materno = %s,
                        correo = %s, rol = %s
                    WHERE id_usuario = %s
                    """,
                    (nombre, apellido_paterno, apellido_materno, correo, rol, id_usuario),
                )
        conn.commit()
        if id_usuario == session['usuario_id']:
            session['usuario_nombre'] = f"{nombre} {apellido_paterno}".strip()
            session['usuario_rol'] = 'admin' if rol == 'admin' else 'usuario'
        flash("Los datos del usuario se actualizaron correctamente.", "success")
    except psycopg2.IntegrityError:
        conn.rollback()
        app.logger.exception("No se pudo actualizar el usuario por una restricción de la base de datos")
        flash("No se pudo actualizar. Verifique que el correo no esté asignado a otra cuenta.", "danger")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al actualizar usuario en PostgreSQL")
        flash("Ocurrió un error al actualizar el usuario.", "danger")
    finally:
        conn.close()

    return redirect(url_for('configuracion'))

@app.route('/usuarios/<int:id_usuario>/eliminar', methods=['POST'])
@admin_required
def eliminar_usuario(id_usuario):
    if id_usuario == session['usuario_id']:
        flash("No puedes eliminar la cuenta con la que iniciaste sesión.", "danger")
        return redirect(url_for('configuracion'))

    conn = get_db_connection()
    if not conn:
        flash("No se pudo conectar con la base de datos.", "danger")
        return redirect(url_for('configuracion'))

    try:
        with conn.cursor() as cursor:
            cursor.execute(
                'SELECT id_usuario, rol FROM public.usuarios WHERE id_usuario = %s',
                (id_usuario,),
            )
            usuario = cursor.fetchone()
            if not usuario:
                flash("El usuario que intentas eliminar ya no existe.", "warning")
                return redirect(url_for('configuracion'))

            rol = str(usuario['rol'] or '').strip().lower()
            if rol in {'admin', 'administrador'}:
                cursor.execute(
                    """
                    SELECT COUNT(*) AS total
                    FROM public.usuarios
                    WHERE LOWER(TRIM(rol)) IN ('admin', 'administrador')
                    """
                )
                if cursor.fetchone()['total'] <= 1:
                    flash("No se puede eliminar al último administrador.", "danger")
                    return redirect(url_for('configuracion'))

            cursor.execute(
                'DELETE FROM public.usuarios WHERE id_usuario = %s',
                (id_usuario,),
            )
        conn.commit()
        flash("El usuario se eliminó correctamente.", "success")
    except psycopg2.IntegrityError:
        conn.rollback()
        app.logger.exception("No se pudo eliminar el usuario por una referencia existente")
        flash("No se puede eliminar: el usuario tiene registros relacionados.", "danger")
    except psycopg2.Error:
        conn.rollback()
        app.logger.exception("Error al eliminar usuario en PostgreSQL")
        flash("Ocurrió un error al eliminar el usuario.", "danger")
    finally:
        conn.close()

    return redirect(url_for('configuracion'))

if __name__ == '__main__':
    app.run(debug=True)