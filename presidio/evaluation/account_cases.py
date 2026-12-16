"""Synthetic explicit account fields shared by rule and real-model tests."""

# Place each spelling near the first and second cuts of both window sizes.
_ACCOUNT_FORMATS = (
    ("repeat", " иван.петров."),
    ("tab", "\tиван.петров."),
    ("nbsp", "\u00a0иван.петров."),
    ("narrow_nbsp", "\u202fиван.петров."),
    ("newline", "\nиван.петров."),
    ("question", " иван.петров?"),
    ("exclamation", " иван.петров!"),
    ("backticks", " `иван.петров`."),
)

ACCOUNT_LOGINS = (
    *(
        (
            f"login_account_{style}_{repeats}",
            "сведения " * repeats + "Учётная запись:" + field + " данные" * 80,
            "иван.петров",
        )
        for repeats in (509, 510, 511, 958, 381, 382, 383, 702)
        for style, field in _ACCOUNT_FORMATS
    ),
    ("account_sign", "Учётная запись: марина.орлова!", "марина.орлова"),
    ("account_nbsp", "Учётная запись:\u00a0марина.орлова.", "марина.орлова"),
    ("account_question", "Учетная запись: марина.орлова?", "марина.орлова"),
    ("account_backticks", "Учётная запись: `михаил.соколов`.", "михаил.соколов"),
    ("account_bold", "**Учётная запись:** михаил.соколов.", "михаил.соколов"),
    ("account_access", "Учётная запись: петров право на вход: да", "петров"),
    ("account_status", "Учётная запись: петров статус: удалена.", "петров"),
)

ACCOUNT_NON_VALUES = (
    ("login_account_neg_empty", "Учётная запись:\nСтатус: активно."),
    ("account_next_field", "Учётная запись:\nОтветственный: не указан."),
    ("account_surname", "Учётная запись: фамилия и имя сотрудника."),
    ("account_name", "Учётная запись: имя и фамилия пользователя."),
    ("account_role", "Учетная запись: пользователь и роль."),
    ("account_sign_in", "Учетная запись: вход в систему."),
    ("account_contact", "Учётная запись: адрес и телефон для связи."),
    ("account_instruction", "Учётная запись: введите имя и пароль."),
    ("account_heading", "Учётная запись: логин и пароль."),
)
