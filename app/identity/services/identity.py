"""读取用户的 Doris 查询凭据。"""

from app.identity import errors
from app.identity.models.account import User
from app.identity.models.doris import DorisQueryIdentity, ResolvedQueryPrincipal
from app.identity.repositories.identity import IdentityPGRepo
from app.identity.services.credential import DorisCredentialCipher


class IdentityService:
    """按用户读取查询身份和凭据。
    职责：业务层组装逻辑，从PG仓库读取数据，使用加密器解密Doris密码，返回可直接用于Doris查询的身份对象
    """

    def __init__(self, repo: IdentityPGRepo) -> None:
        """绑定用户和查询身份仓库。
        :param repo: PG仓储实例，负责和PostgreSQL交互查询用户、Doris凭据记录
        """
        self._repo = repo

    async def list_users(self) -> list[User]:
        """返回全部已初始化用户。
        路由层不直接触碰仓储：纯读也统一走业务层，保证 router → service → repo 一条线
        :return: 全部用户 ORM 实体列表，按主键升序
        """
        return await self._repo.list_users()

    async def get_user_or_raise(self, user_id: int) -> User:
        """按 ID 读取用户，不存在时抛业务异常。
        认人统一入口：路由依赖（X-User-ID 选人）和查询凭据共用这一个校验
        :param user_id: 前端请求头传入的用户id
        :raises UserSelectionRequiredError: 用户不存在时抛出（401，提示重选）
        :return: 校验通过的 User ORM 实体
        """
        user = await self._repo.get_user_by_id(user_id)
        if user is None:
            # 客户端问题：选了不存在的人 → 401，提示重选
            raise errors.UserSelectionRequiredError(detail="所选用户不存在，请重新选择")
        return user

    async def get_query_principal(
        self, user_id: int, cipher: DorisCredentialCipher
    ) -> ResolvedQueryPrincipal:
        """读取查询身份并解密凭据。
        主入口方法：根据用户ID，拿到解密后的Doris查询账号+明文密码，封装成解析后的身份对象
        :param user_id: 前端传入的用户id
        :param cipher: Fernet加密解密工具实例，用来解密数据库中存储的加密密码
        :return: ResolvedQueryPrincipal 包含role、查询用户名、解密后的明文密码
        """
        identity:DorisQueryIdentity = await self._get_query_identity(user_id)
        return ResolvedQueryPrincipal(
            role_name=identity.role_name,
            query_user=identity.query_user,
            password=cipher.decrypt(identity.encrypted_password)
        )

    async def _get_query_identity(self, user_id: int) -> DorisQueryIdentity:
        """按用户绑定的角色读取查询身份。
        私有辅助方法：先查用户，拿到用户绑定的doris角色名，再通过角色名查询对应的Doris凭据记录
        :param user_id: 用户主键ID
        :raises UserSelectionRequiredError: 用户不存在时抛出
        :raises QueryPrincipalNotConfiguredError: 用户存在，但该角色没有配置Doris查询账号凭据时抛出
        :return: DorisQueryIdentity 数据库原始凭据实体（密码是加密后的密文）
        """
        user: User = await self.get_user_or_raise(user_id)
        identity = await self._repo.get_query_identity(user.doris_role_name)
        if identity is None:
            raise errors.QueryPrincipalNotConfiguredError("角色查询身份不存在!")
        return identity