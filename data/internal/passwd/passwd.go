// Package passwd — хеширование паролей в формате, совместимом со старой
// SQLite-базой: pbkdf2-sha256, 100 000 итераций, соль 8 байт hex,
// результат «<hex-соль>$<hex-хеш>». Это позволяет перенести пользователей
// миграцией без сброса паролей.
package passwd

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strings"

	"golang.org/x/crypto/pbkdf2"
)

const iterations = 100_000

// Hash считает хеш пароля с новой случайной солью.
func Hash(password string) (string, error) {
	salt := make([]byte, 8)
	if _, err := rand.Read(salt); err != nil {
		return "", err
	}
	sum := pbkdf2.Key([]byte(password), salt, iterations, 32, sha256.New)
	return hex.EncodeToString(salt) + "$" + hex.EncodeToString(sum), nil
}

// Verify проверяет пароль против сохранённого хеша.
func Verify(password, stored string) bool {
	saltHex, digestHex, ok := strings.Cut(stored, "$")
	if !ok {
		return false
	}
	salt, err := hex.DecodeString(saltHex)
	if err != nil {
		return false
	}
	sum := pbkdf2.Key([]byte(password), salt, iterations, 32, sha256.New)
	return hmac.Equal([]byte(hex.EncodeToString(sum)), []byte(digestHex))
}

// RandomToken возвращает hex-токен длиной n байт (48 hex-символов на 24 байта).
func RandomToken(prefix string, n int) (string, error) {
	buf := make([]byte, n)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return prefix + hex.EncodeToString(buf), nil
}

// ErrBadHash — хеш в базе не в ожидаемом формате.
var ErrBadHash = errors.New("некорректный хеш пароля")
