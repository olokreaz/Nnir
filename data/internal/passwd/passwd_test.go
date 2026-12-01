package passwd

import "testing"

// Хеш, посчитанный старым Python-бэкендом (hashlib.pbkdf2_hmac sha256,
// 100 000 итераций, соль 8 байт hex). Миграция переносит такие хеши как есть,
// поэтому Go обязан их проверять — иначе у всех пользователей сломается вход.
func TestVerifyLegacyPythonHash(t *testing.T) {
	const legacy = "c0ffee00d15ea5e5$a10c30ecf5d10181b6443ff31e8e1a08e9027ea82f191107c3253f42dbcf581c"
	if !Verify("secret123", legacy) {
		t.Fatal("пароль из старой базы не прошёл проверку")
	}
	if Verify("secret124", legacy) {
		t.Fatal("чужой пароль прошёл проверку")
	}
	if Verify("secret123", "мусор") {
		t.Fatal("битый хеш должен отвергаться")
	}
}

// Свежий хеш проверяется тем же кодом и не совпадает с чужим паролем.
func TestHashRoundTrip(t *testing.T) {
	h, err := Hash("пароль-123")
	if err != nil {
		t.Fatal(err)
	}
	if !Verify("пароль-123", h) {
		t.Fatal("свой пароль не прошёл проверку")
	}
	if Verify("пароль-124", h) {
		t.Fatal("чужой пароль прошёл проверку")
	}
}

func TestRandomToken(t *testing.T) {
	tok, err := RandomToken("tok-", 24)
	if err != nil {
		t.Fatal(err)
	}
	if len(tok) != 4+48 || tok[:4] != "tok-" {
		t.Fatalf("неожиданный токен: %q", tok)
	}
	other, _ := RandomToken("tok-", 24)
	if tok == other {
		t.Fatal("токены не должны повторяться")
	}
}
