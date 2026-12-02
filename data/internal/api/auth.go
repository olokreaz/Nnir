package api

import (
	"crypto/rand"
	"errors"
	"math/big"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/olokreaz/nnir/data/internal/db"
	"github.com/olokreaz/nnir/data/internal/passwd"
)

var (
	emailRe     = regexp.MustCompile(`^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$`)
	reservedTLD = map[string]bool{"local": true, "test": true, "invalid": true, "localhost": true, "example": true}
)

func validEmail(email string) bool {
	if !emailRe.MatchString(email) {
		return false
	}
	dot := strings.LastIndex(email, ".")
	if dot < 0 {
		return false
	}
	return !reservedTLD[strings.ToLower(email[dot+1:])]
}

type registerIn struct {
	Name     string `json:"name"`
	Email    string `json:"email"`
	Password string `json:"password"`
}

type verifyIn struct {
	Code string `json:"code"`
}

type loginIn struct {
	Email    string `json:"email"`
	Password string `json:"password"`
}

// userDTO — форма ответа /api/auth/me и вложенного user.
func userDTO(u *db.User) map[string]any {
	return map[string]any{
		"id":          u.ID,
		"name":        u.Name,
		"email":       u.Email,
		"avatarColor": u.AvatarColor,
		"isAdmin":     u.IsAdmin,
	}
}

// code6 — шестизначный код подтверждения (демо: отдаём прямо в ответе).
func code6() string {
	n, err := rand.Int(rand.Reader, big.NewInt(900000))
	if err != nil {
		return "000000"
	}
	return itoa(int(n.Int64()) + 100000)
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var b [12]byte
	i := len(b)
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	return string(b[i:])
}

func (s *Server) register(w http.ResponseWriter, r *http.Request) {
	var in registerIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: name, email, password")
		return
	}
	in.Email = strings.ToLower(strings.TrimSpace(in.Email))
	in.Name = strings.TrimSpace(in.Name)
	if len(in.Name) < 1 || len(in.Name) > 60 {
		fail(w, http.StatusUnprocessableEntity, "Имя: от 1 до 60 символов")
		return
	}
	if !validEmail(in.Email) {
		fail(w, http.StatusUnprocessableEntity, "Проверьте email: адрес не похож на настоящий")
		return
	}
	if len(in.Password) < 6 || len(in.Password) > 128 {
		fail(w, http.StatusUnprocessableEntity, "Пароль: от 6 до 128 символов")
		return
	}
	if _, err := s.store.UserByEmail(r.Context(), in.Email); err == nil {
		fail(w, http.StatusConflict, "Такой email уже зарегистрирован.")
		return
	} else if !errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}

	code := code6()
	s.regMu.Lock()
	// Чистим просроченные коды, чтобы реестр не рос.
	for k, v := range s.regcs {
		if v.Expires.Before(time.Now()) {
			delete(s.regcs, k)
		}
	}
	s.regcs[in.Email] = regCode{Code: code, Name: in.Name, Email: in.Email, Pass: in.Password,
		Expires: time.Now().Add(10 * time.Minute)}
	s.regMu.Unlock()

	writeJSON(w, http.StatusOK, map[string]string{"code": code})
}

func (s *Server) verify(w http.ResponseWriter, r *http.Request) {
	var in verifyIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: code")
		return
	}
	in.Code = strings.TrimSpace(in.Code)

	s.regMu.Lock()
	var match *regCode
	for email, rec := range s.regcs {
		if rec.Code == in.Code && rec.Expires.After(time.Now()) {
			cp := rec
			match = &cp
			_ = email
			break
		}
	}
	s.regMu.Unlock()
	if match == nil {
		fail(w, http.StatusBadRequest, "Неверный или истёкший код.")
		return
	}

	hash, err := passwd.Hash(match.Pass)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось создать аккаунт")
		return
	}
	userID, err := passwd.RandomToken("u-", 8)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось создать аккаунт")
		return
	}
	count, err := s.store.CountUsers(r.Context())
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	isAdmin := count == 0 || (s.cfg.AdminEmail != "" && s.cfg.AdminEmail == match.Email)
	u := &db.User{ID: userID, Name: match.Name, Email: match.Email, PasswordHash: hash,
		AvatarColor: pickColor(match.Name), IsAdmin: isAdmin}
	if err := s.store.CreateUser(r.Context(), u); err != nil {
		s.log.Error("create user", "err", err)
		fail(w, http.StatusConflict, "Такой email уже зарегистрирован.")
		return
	}

	token, err := passwd.RandomToken("tok-", 24)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось создать сессию")
		return
	}
	if err := s.store.CreateSession(r.Context(), token, u.ID); err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось создать сессию")
		return
	}
	s.regMu.Lock()
	delete(s.regcs, match.Email)
	s.regMu.Unlock()

	s.setSessionCookie(w, token)
	writeJSON(w, http.StatusOK, map[string]any{"user": userDTO(u), "token": token})
}

func (s *Server) login(w http.ResponseWriter, r *http.Request) {
	var in loginIn
	if err := decode(r, &in); err != nil {
		fail(w, http.StatusUnprocessableEntity, "Ожидается JSON: email, password")
		return
	}
	in.Email = strings.ToLower(strings.TrimSpace(in.Email))
	u, err := s.store.UserByEmail(r.Context(), in.Email)
	if errors.Is(err, db.ErrNotFound) {
		fail(w, http.StatusNotFound, "Аккаунт с такой почтой не найден.")
		return
	}
	if err != nil {
		fail(w, http.StatusInternalServerError, "Ошибка базы данных")
		return
	}
	if !passwd.Verify(in.Password, u.PasswordHash) {
		fail(w, http.StatusUnauthorized, "Неверный пароль.")
		return
	}
	if u.Banned {
		fail(w, http.StatusForbidden, "Аккаунт заблокирован администратором.")
		return
	}
	token, err := passwd.RandomToken("tok-", 24)
	if err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось создать сессию")
		return
	}
	if err := s.store.CreateSession(r.Context(), token, u.ID); err != nil {
		fail(w, http.StatusInternalServerError, "Не удалось создать сессию")
		return
	}
	s.setSessionCookie(w, token)
	writeJSON(w, http.StatusOK, map[string]any{"user": userDTO(u), "token": token})
}

func (s *Server) logout(w http.ResponseWriter, r *http.Request) {
	if token := s.bearerOrCookie(r); token != "" {
		_ = s.store.DeleteSession(r.Context(), token)
	}
	http.SetCookie(w, &http.Cookie{
		Name: s.cfg.CookieName, Value: "", Path: "/", MaxAge: -1,
		HttpOnly: true, SameSite: http.SameSiteLaxMode,
	})
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func (s *Server) me(w http.ResponseWriter, r *http.Request) {
	u, ok := s.requireUser(w, r, false)
	if !ok {
		return
	}
	writeJSON(w, http.StatusOK, userDTO(u))
}

func (s *Server) setSessionCookie(w http.ResponseWriter, token string) {
	http.SetCookie(w, &http.Cookie{
		Name:     s.cfg.CookieName,
		Value:    token,
		Path:     "/",
		MaxAge:   int(s.cfg.CookieMaxAge.Seconds()),
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
	})
}

// pickColor — тот же набор, что в прежней версии (детерминированно от имени).
func pickColor(name string) string {
	palette := []string{"#ff4d8d", "#b14cff", "#ff2e63", "#7c6cff", "#ff9f45", "#3ddc97"}
	h := 0
	for _, ch := range name {
		h += int(ch)
	}
	return palette[(h%997)%len(palette)]
}
