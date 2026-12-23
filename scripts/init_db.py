"""初始化 PostgreSQL 数据库。"""

import logging
from pathlib import Path
from typing import Any

import dotenv
import psycopg
from omegaconf import OmegaConf
from psycopg import sql
from psycopg.errors import DuplicateDatabase

ROOT_DIR = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT_DIR / "conf"
ENV_FILE = CONFIG_DIR / ".env"
CONFIG_FILE = CONFIG_DIR / "app_config.yaml"

MAINTENANCE_DATABASE = "postgres"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def load_postgres_config() -> dict[str, Any]:
    """从 conf/.env 与 conf/app_config.yaml 读取 PG 连接配置，避免硬编码。"""
    dotenv.load_dotenv(ENV_FILE)
    loaded_cfg = OmegaConf.load(CONFIG_FILE)
    db_cfg = loaded_cfg.auth_postgresql
    return {
        "host": str(db_cfg.host),
        "port": int(db_cfg.port),
        "user": str(db_cfg.user),
        "password": str(db_cfg.password),
    }


class PostgresInitializer:
    """PostgreSQL 数据库初始化器。"""

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
    ) -> None:
        """初始化 PostgreSQL 连接配置。"""
        self._host = host
        self._port = port
        self._user = user
        self._password = password

    def delete_db(self, db_name: str) -> None:
        """数据库存在时删除数据库。"""
        try:
            with (
                psycopg.connect(
                    host=self._host,
                    port=self._port,
                    user=self._user,
                    password=self._password,
                    dbname=MAINTENANCE_DATABASE,
                    autocommit=True,
                ) as connection,
                connection.cursor() as cursor,
            ):
                cursor.execute(
                    "SELECT 1 FROM pg_database WHERE datname = %s",
                    (db_name,),
                )
                if cursor.fetchone() is None:
                    logger.info("数据库 %s 不存在，无需删除", db_name)
                    return

                cursor.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(db_name))
                )
                logger.info("数据库 %s 删除成功", db_name)
        except psycopg.Error:
            logger.exception("数据库 %s 删除失败", db_name)
            raise

    def create_db(self, db_name: str) -> None:
        """数据库不存在时创建数据库。"""
        try:
            with (
                psycopg.connect(
                    host=self._host,
                    port=self._port,
                    user=self._user,
                    password=self._password,
                    dbname=MAINTENANCE_DATABASE,
                    autocommit=True,
                ) as connection,
                connection.cursor() as cursor,
            ):
                cursor.execute(
                    "SELECT 1 FROM pg_database WHERE datname = %s",
                    (db_name,),
                )
                if cursor.fetchone() is not None:
                    logger.info("数据库 %s 已存在，无需创建", db_name)
                    return

                try:
                    cursor.execute(
                        sql.SQL("CREATE DATABASE {} OWNER {}").format(
                            sql.Identifier(db_name),
                            sql.Identifier(self._user),
                        )
                    )
                except DuplicateDatabase:
                    logger.info("数据库 %s 已由其他进程创建", db_name)
                    return

                logger.info("数据库 %s 创建成功", db_name)
        except psycopg.Error:
            logger.exception("数据库 %s 创建失败", db_name)
            raise


if __name__ == "__main__":
    db_config = load_postgres_config()

    initializer = PostgresInitializer(
        host=db_config["host"],
        port=db_config["port"],
        user=db_config["user"],
        password=db_config["password"],
    )

    initializer.delete_db("auth")
    initializer.create_db("auth")
    initializer.delete_db("meta")
    initializer.create_db("meta")
    initializer.delete_db("langgraph")
    initializer.create_db("langgraph")
