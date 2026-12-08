# Configuración del servidor web (la usa Render al arrancar la página)
import os
bind = "0.0.0.0:%s" % os.environ.get("PORT", "8080")
workers = 1      # UN solo proceso: así hay un solo revisor del sFTP
threads = 4
timeout = 120
preload_app = False   # cada proceso que atiende páginas carga su propio programa
accesslog = "-"  # muestra cada visita en los Logs (GET /login 200 ...)
errorlog = "-"
