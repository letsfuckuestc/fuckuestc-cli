package errors

// ExitCode mirrors Python fuckuestc_cli.errors.ExitCode (0..8).
type ExitCode int

const (
	OK          ExitCode = 0
	Error       ExitCode = 1
	Usage       ExitCode = 2
	Auth        ExitCode = 3
	Permission  ExitCode = 4
	NotFound    ExitCode = 5
	Conflict    ExitCode = 6
	RateLimited ExitCode = 7
	Incomplete  ExitCode = 8
)

// CliError is a structured CLI error mapped to deterministic exit codes.
type CliError struct {
	Message  string
	ExitCode ExitCode
	Hint     string
	Payload  any
}

func (e *CliError) Error() string {
	return e.Message
}

func New(message string, code ExitCode) *CliError {
	return &CliError{Message: message, ExitCode: code}
}

func WithHint(message string, code ExitCode, hint string) *CliError {
	return &CliError{Message: message, ExitCode: code, Hint: hint}
}

func WithPayload(message string, code ExitCode, hint string, payload any) *CliError {
	return &CliError{Message: message, ExitCode: code, Hint: hint, Payload: payload}
}
