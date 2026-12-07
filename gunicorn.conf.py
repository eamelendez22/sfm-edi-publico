# Configuración del servidor web (la usa Railway al arrancar la página)
import os
bind = "0.0.0.0:%s" % os.environ.get("PORT", "8080")
workers = 1      # UN solo proceso: así hay un solo revisor del sFTP
threads = 4
timeout = 120
