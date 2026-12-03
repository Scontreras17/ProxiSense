# ProxiSense · Documentación técnica

> **Proyecto experimental de conteo de personas sin cámaras**  
> Programación Robótica · Evaluación E3

[Inicio del repositorio](../README.md) · [Guía de conteo y pruebas](people-counting.md) · [Configuración del servidor](../server/README.md) · [Tablero de Trello](https://trello.com/b/MhFW49yd/proxisense) · [Dashboard](https://proxisense-radar.duckdns.org/)

## 1. Problema y propósito

Conocer la ocupación de un recinto mediante conteo manual requiere atención constante y puede acumular errores. ProxiSense explora una alternativa para un local pequeño: estimar las personas presentes a partir de entradas y salidas detectadas en una puerta, sin grabar imágenes.

El cliente potencial es el encargado de un recinto que quiere consultar una ocupación aproximada y los movimientos recientes. **Es un prototipo experimental**: no identifica personas y su precisión debe comprobarse en el montaje real.

## 2. Arquitectura y componentes

```mermaid
flowchart LR
    S["LiDAR 8×8"] -->|USB serie| P["PC · Python"]
    P -->|HTTPS| A["AWS · FastAPI y SQLite"]
    A -->|HTTPS| W["Dashboard web"]
```

| Componente | Función y conexión |
| --- | --- |
| LiDAR 8×8 | Mide distancias en 64 zonas; se conecta por USB al PC. |
| Computador con Python | Recibe las filas, construye matrices completas, filtra el fondo y cuenta los cruces. |
| Servidor AWS | Recibe estados y eventos por HTTPS; FastAPI los expone y SQLite conserva el historial. |
| Navegador | Muestra ocupación estimada, entradas, salidas, estado e información técnica. |

El montaje previsto sitúa el sensor junto a la puerta, aproximadamente a 2 m de altura y con orientación lateral. Debe permanecer fijo y permitir que el recorrido atraviese su campo de visión. Ajustar la posición según las pruebas del lugar.

## 3. Flujo de funcionamiento

1. El sensor transmite filas de ocho distancias. El lector publica una matriz completa cuando reúne las ocho filas en orden.
2. El contador descarta distancias inválidas y, si existe una calibración, compara la lectura con el fondo. Agrupa celdas y sigue el centro del grupo mayor.
3. El algoritmo busca un recorrido entre un lado y el otro pasando por el centro. El lado de entrada configurado determina si suma entrada o salida.
4. Python actualiza los totales y la ocupación estimada, y envía el estado y los eventos al servidor.
5. La página recibe el estado y presenta los datos. La ocupación parte de un valor inicial conocido y no baja de cero.

El contador sigue un grupo de celdas, no reconoce identidades. Personas juntas, cruces rápidos y cambios en el entorno pueden afectar el resultado.

## 4. Requisitos y preparación

- Sensor LiDAR 8×8, conexión USB/serie y un PC con Python 3.10 o superior.
- Puerto serie identificado (por ejemplo, `COM3`; cambia el ejemplo por el puerto real).
- Dependencias del proyecto. Para el dashboard remoto se necesita red y servidor configurado.
- Para el envío: URL del servidor, clave API y nombre del dispositivo. El acceso al panel usa sus propias credenciales.

Desde PowerShell, dentro del repositorio:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip install -e .
Copy-Item .env.example .env
```

Edita `.env` con `LIDAR_PORT`, `PROXISENSE_SERVER_URL`, `PROXISENSE_API_KEY` y, opcionalmente, `PROXISENSE_DEVICE`. Usa los valores reales configurados para tu instalación. No subas contraseñas ni claves al repositorio.

## 5. Calibración y ejecución

Con el sensor inmóvil y la puerta despejada:

```powershell
test-radar calibrate --port COM3 --duration 10 --margin 150
test-radar count --port COM3 --entry-side left --initial-occupancy 0
```

La calibración se guarda en `data/baseline.json`. Repite si cambia el montaje o el fondo. `--entry-side left` indica desde qué lado se considera una entrada; utiliza `right` si la orientación instalada lo requiere. El valor inicial debe coincidir con las personas que ya hay dentro.

El comando `count` es el utilizado para esta demostración. `python proxisense.py` inicia el modo de monitor de presencia, que tiene otro propósito.

## 6. Versión y demostración E3

Antes de presentar, registra el resultado de `git rev-parse HEAD` en el PC y en el servidor y confirma que corresponden a la versión que se evaluará. El commit candidato registrado durante la preparación es [35f0bfd](https://github.com/Scontreras17/ProxiSense/commit/35f0bfd71ed92234d08bc7cab503c68b23ad1ba4); confirmar si sigue siendo el evaluado.

Con ocupación inicial cero, explica qué ocurrirá antes de ejecutar: una entrada debería aumentar el conteo y la ocupación a uno; una salida debería aumentarse en su contador y devolver la ocupación a cero. Muestra sensor, terminal y web. Si un resultado es distinto, regístralo tal como se observa.

## 7. Pruebas y evidencias

La [tarjeta E3 de pruebas](https://trello.com/c/az3e1m34) contiene tres casos de entrada, salida y ausencia de cruce con resultados de matrices **simuladas**. Las pruebas físicas, su comparación con terminal y web y la evidencia correspondiente deben registrarse tras ejecutarlas. El relato de pruebas exploratorias previas no incluye una grabación ni mediciones completas.

Para cada caso, documenta condición, versión, configuración, resultado esperado, resultado observado y evidencia. El [seguimiento de hallazgo y mejora](https://trello.com/c/9gdz18fJ) debe enlazar el cambio y una repetición comparable. Pruebas de software:

```powershell
python -m unittest discover -s tests
```

## 8. Frecuencia y límites

El intervalo objetivo de 10 ms equivale a 100 Hz, pero **no demuestra que el sensor entregue 100 matrices por segundo**. Debe informarse la frecuencia real de matrices completas observada durante la prueba. La latencia de la web también depende del sensor, la confirmación de trayectoria, la red y el servidor.

El sistema puede omitir cruces o generar falsos positivos. Su ocupación es una estimación y no está validada como control crítico de aforo. La capacidad configurada en la interfaz se guarda en el navegador; el máximo histórico de ocupación no está disponible.

## 9. Código y recursos

| Área | Archivo |
| --- | --- |
| Lectura serie y matrices | [sensor.py](../src/test_radar/sensor.py) |
| Calibración del entorno | [baseline.py](../src/test_radar/baseline.py) |
| Decisión de cruces | [people_counter.py](../src/test_radar/people_counter.py) |
| Comandos de ejecución | [cli.py](../src/test_radar/cli.py) |
| Envío de datos | [reporter.py](../src/test_radar/reporter.py) |
| API y persistencia | [app.py](../server/app.py) |
| Interfaz | [index.html](../server/static/index.html) |
| Pruebas | [tests](../tests/) |

Si una lectura serie llega cortada, el lector la descarta; una matriz incompleta no se publica como trama completa. Si falla la red, el conteo local continúa y el envío usa una cola temporal limitada en memoria. Consulta la [guía detallada](people-counting.md) para el comportamiento y los parámetros.
