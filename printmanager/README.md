# Impresión IPP: comportamiento y diagnóstico

Las decisiones comunes viven en `ipp_policy.py`. Se aplican según las capacidades
y los estados IPP, no según la marca. Se conservan el formato seleccionado, las
copias, el papel y el dúplex. El límite previo de 600 dpi para URF/PWG sigue vigente;
estas correcciones no añaden cambios de resolución.

- Antes de convertir a raster se consulta si la impresora acepta trabajos.
  `spool-area-full` impide iniciar otra conversión grande. Una lista de trabajos
  vacía no demuestra que la memoria de recepción esté libre.
- Gzip se habilita solo cuando está anunciado y el raster supera 64 MiB. Se pasa
  el raster original a `ipptool`, con el atributo IPP `compression=gzip` **y** la
  directiva `COMPRESSION gzip`. CUPS descomprime automáticamente los archivos gzip
  usados como `FILE`; precomprimir y declarar únicamente el atributo enviaba datos
  sin comprimir bajo una declaración gzip. No hace falta un segundo temporal gzip.
- El envío mantiene su timeout independiente de la conversión y del sondeo.
  Durante `Send-Document` la impresora puede empezar a imprimir y detenerse por
  papel mientras aún recibe datos.
- `processing-stopped` y `pending-held` representan pausas recuperables. Se consulta
  el estado de la impresora para mostrar papel o atasco. La consulta adicional usa
  el timeout corto de estado; si falla, se conserva el estado conocido del trabajo.
- El estado actual prevalece sobre motivos antiguos: la MFC-L2800DW puede conservar
  `printer-stopped` incluso después de reanudar la impresión.
- El cierre del envío no debe sobrescribir el estado registrado por el monitor.
  Una pausa por papel se muestra aunque el worker siga enviando.
- No se cambia automáticamente de formato, reinicia la impresora ni reenvía un
  documento tras un fallo ambiguo: podría haber páginas ya impresas.

Si aparece `resources-are-not-ready`, consultar el estado de la impresora. Si indica
memoria llena, cancelar el intento identificado y comprobar de nuevo. Si continúa
sin aceptar trabajos y la limpieza remota no responde, puede requerir un reinicio
físico. Si indica falta de papel, cargar la bandeja solicitada y continuar el mismo
trabajo, sin reenviarlo. Revisar siempre las páginas impresas antes de un reintento.

Las regresiones se prueban con `python manage.py test printmanager --noinput`.
`IppWireTests` usa `ipptool` y un receptor HTTP/IPP local para comprobar los bytes
reales enviados con y sin gzip; no envía nada a impresoras físicas. Las pruebas de
capacidades incluyen varios fabricantes. Cualquier excepción futura para un modelo
debe acompañarse de evidencia y una regresión que preserve el resto de equipos.
