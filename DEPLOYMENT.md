# Despliegue de SIGECU

## Preparación

- Vercel detecta la aplicación Flask desde `app.py`.
- `.python-version` fija Python 3.12. Las dependencias se declaran de forma coincidente en `requirements.txt` y `pyproject.toml`.
- El comando de build sincroniza `static/` con `public/static/`, que Vercel sirve como contenido estático. Incluye y sube también `public/static/` a GitHub.
- No subas `.env` ni pongas contraseñas en el código. `.gitignore` excluye los archivos locales de entorno.

## 1. Preparar Supabase

1. Crea un proyecto en Supabase y guarda la contraseña de la base de datos en un gestor seguro.
2. La aplicación requiere las tablas existentes `usuarios`, `alumnos`, `platillos`, `turnos` y `reportes`. El código crea `turnos_pendientes` y `turno_compartido`, pero no crea las tablas principales. Exporta el esquema y los datos de tu PostgreSQL actual e impórtalos en el proyecto nuevo antes de desplegar.
3. Si migras desde PostgreSQL, instala las herramientas cliente `pg_dump` y `psql`. En PowerShell, exporta la base actual y después impórtala usando el pooler de sesión de Supabase (puerto `5432`), no el pooler de transacciones:

   ```powershell
   pg_dump -h <HOST_ORIGEN> -p 5432 -U <USUARIO_ORIGEN> -d <BASE_ORIGEN> --schema=public --no-owner --no-acl --format=plain --file=sigecu.sql

   $env:PGSSLMODE = "require"
   psql -h <HOST_POOLER_SUPABASE> -p 5432 -U "postgres.<PROJECT_REF>" -d postgres --set ON_ERROR_STOP=on --file=sigecu.sql
   Remove-Item Env:PGSSLMODE
   ```

   Sustituye los marcadores por los valores de origen y los que muestra **Connect → Session pooler** en Supabase. Las herramientas solicitarán las contraseñas en la terminal. Si ya tienes un respaldo SQL, puedes importarlo en lugar de volver a exportar.
4. Asegúrate de tener disponible la extensión `pgcrypto`, necesaria para validar y crear contraseñas. Si la importación no la habilitó, ejecuta en el SQL Editor:

   ```sql
   CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions;
   ```

5. En **Connect**, copia la URI de **Transaction pooler**. Para el entorno serverless de Vercel, Supabase recomienda el pooler de transacciones. Añade `sslmode=require` a la URI y conserva el usuario, host y puerto que entrega Supabase; no construyas el host manualmente.

## 2. Subir el proyecto a GitHub

1. Crea un repositorio privado y agrega la carpeta del proyecto.
2. Comprueba que `.env` no esté seleccionado para subir. Sube `.env.example`, no el archivo `.env`.
3. Incluye los archivos de la aplicación, `static/`, `public/static/`, `templates/`, `requirements.txt`, `.python-version`, `pyproject.toml` y `build.py`.

## 3. Configurar Vercel

1. En Vercel, elige **Add New Project** e importa el repositorio de GitHub.
2. Antes del primer despliegue, agrega estas variables de entorno en **Project Settings → Environment Variables**:
   - `DATABASE_URL`: URI del pooler de transacciones de Supabase, con `sslmode=require`.
   - `FLASK_SECRET_KEY`: genera una clave nueva localmente con `python -c "import secrets; print(secrets.token_hex(32))"`. No reutilices la clave de desarrollo.
3. Asigna las variables a **Production** y **Preview** (y a **Development** si vas a usar `vercel dev`).
4. Deja que Vercel detecte Flask/Python; no sobrescribas el comando de build ni el directorio de salida, porque `pyproject.toml` ejecuta la copia de recursos estáticos. Cada push posterior a la rama conectada generará otro despliegue.

## 4. Comprobar el despliegue

1. Abre la URL de producción y confirma que carguen el CSS y el ícono de marca.
2. Inicia sesión con un usuario que hayas importado en Supabase.
3. Prueba abrir un turno, registrar un alumno, registrar una entrada y consultar reportes.
4. Si falla, revisa **Vercel → Deployments → Functions/Runtime Logs**. Confirma también que `DATABASE_URL` usa el pooler de transacciones, que incluye `sslmode=require` y que el proyecto Supabase contiene las tablas y datos importados.

La aplicación se conecta directamente a PostgreSQL desde el backend; no necesita una clave Supabase `anon` ni `service_role` en el navegador.

Documentación oficial: [Flask en Vercel](https://vercel.com/docs/frameworks/backend/flask), [conexiones PostgreSQL de Supabase](https://supabase.com/docs/guides/database/connecting-to-postgres) y [backup/restauración de Supabase](https://supabase.com/docs/guides/platform/migrating-within-supabase/backup-restore).
