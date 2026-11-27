# Conteo de personas por puerta

## Montaje y flujo

Fija el LiDAR 8×8 en el marco superior, aproximadamente a 2 m en el montaje previsto, con orientación lateral. Comprueba en el panel que un cruce atraviese las columnas de un lado al otro. Mantén fija la puerta durante la calibración y las pruebas.

```mermaid
flowchart LR
    S["LiDAR 8×8"] -->|USB serie| P["PC · Python"]
    P -->|HTTPS · eventos y estado| A["AWS · FastAPI y SQLite"]
    A -->|HTTPS · estado| W["Navegador · matriz y conteos"]
```

En el PC, Python reúne ocho filas consecutivas, descarta el fondo y los grupos menores que el mínimo, y sigue el centroide del grupo mayor. Se confirma un lado, un paso por el centro y el lado opuesto. Así se rechazan los saltos directos entre extremos. El conteo es local y sigue funcionando si se pierde la red. El envío usa un hilo aparte y conserva hasta 200 eventos en memoria durante un corte.

## Preparación y ejecución

Instala Python 3.10 o superior y las dependencias del [README](../README.md). Conecta el LiDAR por USB, identifica su puerto y configura `PROXISENSE_SERVER_URL`, `PROXISENSE_API_KEY` y, opcionalmente, `PROXISENSE_DEVICE` en `.env`. El servidor se prepara siguiendo [la guía de AWS](../server/README.md). Cambia COM3 por el puerto de tu equipo.

```powershell
test-radar calibrate --port COM3 --duration 10 --margin 150
test-radar count --port COM3 --entry-side left --initial-occupancy 0
```

Calibra con el paso despejado y el sensor inmóvil. Repite si cambias la orientación, mueves objetos en el campo de visión o modificas la posición de la puerta. La calibración se guarda en `data/baseline.json`. Si al entrar ves una salida, usa `--entry-side right`. Empieza con `--min-cells 2 --stable-frames 2`. Si quedan falsos positivos, cambia una variable por vez, por ejemplo `--min-cells 3`, y repite las pruebas de entrada y salida para detectar pérdidas. Ajusta `--threshold` al alcance útil medido en la puerta.

## Frecuencia y latencia

El panel informa la frecuencia de matrices completas medida en el PC. El modo de conteo ofrece el último estado cada 200 ms y lo envía también al confirmar un cruce. El servidor publica el estado por una conexión SSE. Si se interrumpe, el panel consulta el estado cada 500 ms mientras se restablece la conexión. La demora real incluye la confirmación en el LiDAR, la red, el procesamiento y la publicación al navegador. Los intervalos configurados sirven como referencia para la medición. Mide por separado el tiempo desde el paso físico hasta la confirmación y desde la confirmación en la terminal hasta el cambio de contador en la web.

El seguimiento usa un solo grupo de celdas. Prueba con una persona a la vez. Un paso demasiado rápido puede omitir la zona central y quedar sin contar. La ocupación parte del valor inicial de la sesión y se limita a cero al registrar salidas.

## Validación E3 y evidencias para Trello

Antes de la demostración, indica que harás un cruce de entrada y después uno de salida, partiendo de ocupación cero. Muestra el montaje, la terminal y el panel. Para cada caso, crea una tarjeta o enlaza su evidencia y registra versión, configuración, condición, esperado, observado y responsable.

| Caso | Condición | Resultado esperado | Evidencia que se debe adjuntar |
| --- | --- | --- | --- |
| P1 · Entrada | Una persona cruza hacia dentro desde el lado configurado | Una entrada nueva y ocupación de 0 a 1 en terminal y web | Video con el cruce, la terminal y la web |
| P2 · Salida | La misma persona recorre el sentido contrario | Una salida nueva y ocupación de 1 a 0 | Video y registro de cruces |
| P3 · Falsos positivos | Puerta despejada durante 60 s, luego aproximación hasta el centro y vuelta al mismo lado | Ningún cruce nuevo | Video y totales iniciales y finales |
| P4 · Latencia | Repite diez cruces individuales con el panel y la terminal visibles en una grabación | El panel refleja cada cruce. Registra mediana, máximo y cantidad de cruces visibles | Tabla por cruce con tiempos de confirmación y cambio web |

Los resultados físicos deben anotarse al ejecutar las pruebas. Para acreditar la mejora, vincula el hallazgo de P3 o P4, el commit evaluado y la repetición con el mismo montaje y condiciones. Para el aporte individual, registra la calibración y la validación que ejecutaste, adjunta la evidencia e identifica qué ajuste mejoró el resultado.

El [contador](../src/test_radar/people_counter.py) implementa la confirmación de los lados. El [lector](../src/test_radar/sensor.py) ensambla las matrices. El [reportero](../src/test_radar/reporter.py) envía la telemetría, la [API](../server/app.py) la registra y el [panel](../server/static/index.html) la muestra. Las [pruebas reproducibles](../tests) se ejecutan con `python -m unittest discover -s tests`.
