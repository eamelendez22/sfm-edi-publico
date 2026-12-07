# Centro EDI (204 / 990 / 214 / 997)

Página web para recibir ofertas de carga EDI 204 por sFTP, responder con 990,
reportar estatus con 214 y mandar el acuse 997 automático.

Toda la configuración privada (servidor, usuario y contraseña del sFTP,
correo, códigos) se pone en **variables de entorno** de la plataforma.
Este repositorio no contiene contraseñas ni datos de clientes.

Variables: `CODIGO_INSTALACION`, `SFTP_HOST`, `SFTP_USUARIO`, `SFTP_PASSWORD`,
`SMTP_USUARIO`, `SMTP_PASSWORD` (o `BREVO_API_KEY` + `SMTP_REMITENTE`),
`APP_URL`, `DATA_DIR`, `TZ`, `SECRET_KEY`.
