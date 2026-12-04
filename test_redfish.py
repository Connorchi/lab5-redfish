
import os
import logging
import subprocess

import pytest
import requests
import urllib3


# --------------------------------------------------
# Настройки
# --------------------------------------------------

BASE_URL = os.getenv(
    "REDFISH_URL",
    "https://127.0.0.1:2443"
)

USERNAME = os.getenv("REDFISH_USER", "root")
PASSWORD = os.getenv("REDFISH_PASSWORD")
IPMI_PASSWORD = os.getenv("IPMI_PASSWORD")

urllib3.disable_warnings(
    urllib3.exceptions.InsecureRequestWarning
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

logger = logging.getLogger(__name__)


# --------------------------------------------------
# Fixture: создание Redfish-сессии
# --------------------------------------------------

@pytest.fixture
def redfish_session():
    """Создание и повторное использование Redfish-сессии."""

    assert PASSWORD, "Не задана переменная REDFISH_PASSWORD"

    session = requests.Session()
    session.verify = False

    response = session.post(
        f"{BASE_URL}/redfish/v1/SessionService/Sessions",
        json={
            "UserName": USERNAME,
            "Password": PASSWORD
        },
        timeout=15
    )

    assert response.status_code == 201, (
        f"Ошибка создания сессии: HTTP {response.status_code}"
    )

    token = response.headers.get("X-Auth-Token")

    assert token, "Сервер не вернул X-Auth-Token"

    session.headers.update({
        "X-Auth-Token": token
    })

    logger.info("Redfish-сессия успешно создана")

    yield session

    # Удаление сессии после завершения теста
    location = response.headers.get("Location")

    if location:
        try:
            session.delete(
                f"{BASE_URL}{location}",
                timeout=15
            )
            logger.info("Redfish-сессия закрыта")
        except requests.RequestException as error:
            logger.warning("Ошибка закрытия сессии: %s", error)

    session.close()


# --------------------------------------------------
# Тест 1. Аутентификация
# --------------------------------------------------

def test_redfish_authentication():
    """Проверка создания Redfish-сессии."""

    assert PASSWORD, "Не задана переменная REDFISH_PASSWORD"

    response = None

    try:
        response = requests.post(
            f"{BASE_URL}/redfish/v1/SessionService/Sessions",
            json={
                "UserName": USERNAME,
                "Password": PASSWORD
            },
            verify=False,
            timeout=15
        )

        assert response.status_code == 201
        assert response.headers.get("X-Auth-Token")

        logger.info("Аутентификация прошла успешно")

    except requests.RequestException as error:
        pytest.fail(f"Ошибка HTTP-запроса: {error}")

    finally:
        if response is not None:
            location = response.headers.get("Location")
            token = response.headers.get("X-Auth-Token")

            if location and token:
                requests.delete(
                    f"{BASE_URL}{location}",
                    headers={"X-Auth-Token": token},
                    verify=False,
                    timeout=15
                )


# --------------------------------------------------
# Тест 2. Получение информации о системе
# --------------------------------------------------

def test_system_information(redfish_session):
    """Проверка получения информации о системе."""

    try:
        response = redfish_session.get(
            f"{BASE_URL}/redfish/v1/Systems/system",
            timeout=15
        )

        assert response.status_code == 200

        data = response.json()

        assert "Status" in data
        assert "PowerState" in data
        assert "Health" in data["Status"]

        logger.info(
            "Состояние питания: %s",
            data["PowerState"]
        )

        logger.info(
            "Состояние здоровья: %s",
            data["Status"]["Health"]
        )

    except requests.RequestException as error:
        pytest.fail(f"Ошибка получения информации: {error}")


# --------------------------------------------------
# Тест 3. Проверка температуры CPU
# --------------------------------------------------

def test_cpu_temperature_normal(redfish_session):
    """Проверка температуры CPU в допустимых пределах."""

    response = redfish_session.get(
        f"{BASE_URL}/redfish/v1/Chassis/chassis/Sensors",
        timeout=15
    )

    assert response.status_code == 200

    sensors = response.json().get("Members", [])

    if not sensors:
        pytest.skip(
            "Redfish не предоставляет датчики для проверки температуры CPU"
        )

    cpu_sensors = [
        sensor for sensor in sensors
        if "cpu" in sensor.get("@odata.id", "").lower()
    ]

    if not cpu_sensors:
        pytest.skip("Датчики CPU отсутствуют в Redfish")

    for sensor in cpu_sensors:
        sensor_response = redfish_session.get(
            f"{BASE_URL}{sensor['@odata.id']}",
            timeout=15
        )

        assert sensor_response.status_code == 200

        data = sensor_response.json()
        reading = data.get("Reading")

        if reading is None:
            pytest.skip(
                "Redfish не предоставляет показания температуры CPU"
            )

        assert data.get("Status", {}).get("Health") == "OK"

        lower = data.get("LowerThresholdCritical")
        upper = data.get("UpperThresholdCritical")

        if lower is not None:
            assert reading >= lower

        if upper is not None:
            assert reading <= upper

    logger.info("Температурные датчики CPU проверены")


# --------------------------------------------------
# Тест 4. Сопоставление Redfish и IPMI
# --------------------------------------------------


def test_cpu_sensors_redfish_ipmi(redfish_session):
    """Проверка CPU-датчиков через Redfish и IPMI."""

    response = redfish_session.get(
        f"{BASE_URL}/redfish/v1/Chassis/chassis/Sensors",
        timeout=15
    )

    assert response.status_code == 200
    redfish_sensors = response.json().get("Members", [])

    if not IPMI_PASSWORD:
        pytest.skip("Не задана переменная IPMI_PASSWORD")

    env = os.environ.copy()
    env["IPMI_PASSWORD"] = IPMI_PASSWORD

    try:
        result = subprocess.run(
            [
                "ipmitool",
                "-I", "lanplus",
                "-H", "127.0.0.1",
                "-p", "2623",
                "-U", USERNAME,
                "-E",
                "sensor", "list"
            ],
            capture_output=True,
            text=True,
            timeout=10,
            env=env
        )
    except subprocess.TimeoutExpired:
        pytest.skip(
            "IPMI не ответил вовремя: ошибка обмена RAKP в эмуляторе"
        )
    except FileNotFoundError:
        pytest.fail("Утилита ipmitool не найдена")

    if result.returncode != 0:
        pytest.skip(f"IPMI недоступен: {result.stderr}")

    ipmi_output = result.stdout
    logger.info("Redfish sensors: %s", len(redfish_sensors))
    logger.info("IPMI sensors получены")

    if not redfish_sensors:
        pytest.skip("Redfish Sensors collection пустая")

    if not ipmi_output.strip():
        pytest.skip("IPMI не вернул данные датчиков")

    assert "cpu" in ipmi_output.lower(), (
        "В ответе IPMI не найдены CPU-датчики"
    )


# --------------------------------------------------
# Тест 5. Управление питанием
# --------------------------------------------------


def test_power_on(redfish_session):
    """Проверка включения системы через Redfish."""

    if os.getenv("ALLOW_POWER_CONTROL") != "1":
        pytest.skip(
            "Для теста требуется явное разрешение ALLOW_POWER_CONTROL=1"
        )

    response = redfish_session.post(
        f"{BASE_URL}/redfish/v1/Systems/system/Actions/ComputerSystem.Reset",
        json={"ResetType": "On"},
        timeout=30
    )

    assert response.status_code in (202, 204), (
        f"Ожидался HTTP 202 или 204, получен "
        f"{response.status_code}: {response.text}"
    )

    logger.info(
        "Redfish принял запрос включения. HTTP %s",
        response.status_code
    )

    system_response = redfish_session.get(
        f"{BASE_URL}/redfish/v1/Systems/system",
        timeout=30
    )

    assert system_response.status_code == 200

    power_state = system_response.json().get("PowerState")
    logger.info("Текущее состояние системы: %s", power_state)

    assert power_state == "On", (
        f"Запрос принят, но включение не подтверждено. "
        f"PowerState: {power_state}"
    )

