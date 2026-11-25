"""Doris 查询密码的加密与解密。"""
from cryptography.fernet import Fernet, InvalidToken

from app.identity.errors import DorisCredentialError


class DorisCredentialCipher:
    """使用 Fernet 加密与解密 Doris 查询密码。
    核心编码规则：
    1. Fernet 加密库**只接收 bytes（字节）**，不接收 Python str（字符串）
    2. str：给人看的文本；bytes：给程序/加密函数处理的原始字节
    3. 明文密码（可能含中文）：utf-8 互转
    4. Fernet密钥、加密后的密文（base64）：只有ASCII字符，用ascii互转
    """

    def __init__(self, encryption_key: str) -> None:
        """使用 Fernet 密钥初始化凭据加密器。
        Fernet 密钥是 base64url 字符串，规定只能是 ASCII 字符。
        """
        try:
            # encode：字符串 → 字节。密钥是ascii字符组成的串，转成字节给Fernet
            self._fernet = Fernet(encryption_key.encode("ascii"))
        except (ValueError, UnicodeEncodeError) as exc:
            raise ValueError("无效的加密密钥") from exc

    def encrypt(self, password: str) -> str:
        """加密 Doris 查询密码。
        password：str 字符串，给人阅读的明文（支持中文）
        返回：ascii密文字符串（base64），可以直接存数据库
        """
        if not password:
            raise ValueError("密码不能为空")

        # encode("utf-8")：str → bytes
        # 字符串是文本，加密函数不能直接处理文本；要先转成二进制字节
        pwd_bytes = password.encode("utf-8")
        # Fernet 只认 bytes，对字节做加密
        encrypted_bytes = self._fernet.encrypt(pwd_bytes)
        # decode("ascii")：bytes → str
        # 加密输出是base64字节，全部是ASCII字符，转回字符串方便入库保存
        return encrypted_bytes.decode("ascii")

    def decrypt(self, encrypted_password: str) -> str:
        """解密 Doris 查询密码。
        encrypted_password：数据库读出的密文字符串
        返回：原始明文密码 str
        """
        try:
            # encode("ascii")：密文字符串 → 字节，传给解密函数
            encrypted_bytes = encrypted_password.encode("ascii")
            # Fernet解密，返回原始明文的字节
            pwd_bytes = self._fernet.decrypt(encrypted_bytes)
            # decode("utf-8")：字节 → 字符串
            # 把加密前用utf-8编码的字节还原成可读文本
            return pwd_bytes.decode("utf-8")
        except (InvalidToken, UnicodeDecodeError, UnicodeEncodeError) as exc:
            raise DorisCredentialError("Doris 查询凭据解密失败") from exc

if __name__ == '__main__':
    key = "xxxjjjj中文"
    print(key.encode("utf-8"))