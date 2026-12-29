"""Shell completion generation for the standalone CLI."""

from .categories import CATEGORIES

COMMANDS = (
    "setup",
    "init",
    "apply",
    "project",
    "status",
    "pull",
    "push",
    "sync",
    "list",
    "package",
    "reset",
    "deploy",
    "share",
    "config",
    "memory",
    "hooks",
    "msg",
    "agents",
    "autoupdate",
    "memguard",
    "apps",
    "repos",
    "site",
    "waiting",
    "gui",
    "desktop",
    "skill",
    "completion",
    "update",
    "version",
    "help",
    "--version",
    "--help",
    "-V",
    "-h",
)
TOOLS = (
    "claude",
    "codex",
    "agy",
    "all",
    "antigravity",
    "antigravity-cli",
    "antigravity_cli",
)
TOOL_COMMANDS = ("init", "apply", "project", "status", "pull", "push", "sync")
CATEGORY_COMMANDS = ("apply", "init", "status")
SETUP_OPTIONS = ("--data-dir", "--repo-url", "--remote-name", "--replace-remote")
DEPLOY_OPTIONS = ("--profile", "--save-as", "--remove")
HOOKS_COMMANDS = ("list", "enable", "disable", "share", "unshare", "sync")
MEMORY_COMMANDS = (
    "status", "enable", "disable", "adopt", "release", "path", "push",
    "handoff", "autopush", "prune", "rekey",
)
AGENTS_COMMANDS = (
    "list", "restart", "reload-plugins", "rc", "spawn", "send", "keep", "close", "reopen",
    "switch-account", "remove-worktree", "prune-merged", "tidy", "agy-accounts",
)
SPAWN_OPTIONS = ("--name", "--cwd", "--brief", "--prompt", "--keep", "--account", "--model", "--effort")
AUTOUPDATE_COMMANDS = (
    "status", "enable", "disable", "run", "restart-sessions", "reload-plugins", "tidy",
)
SHELLS = ("bash", "powershell")


def bash_completion() -> str:
    commands = " ".join(COMMANDS)
    tools = " ".join(TOOLS)
    tool_commands = "|".join(TOOL_COMMANDS)
    category_commands = "|".join(CATEGORY_COMMANDS)
    categories = " ".join(CATEGORIES)
    setup_options = " ".join(SETUP_OPTIONS)
    deploy_options = " ".join(DEPLOY_OPTIONS)
    memory_commands = " ".join(MEMORY_COMMANDS)
    agents_commands = " ".join(AGENTS_COMMANDS)
    spawn_options = " ".join(SPAWN_OPTIONS)
    hooks_commands = " ".join(HOOKS_COMMANDS)
    autoupdate_commands = " ".join(AUTOUPDATE_COMMANDS)
    shells = " ".join(SHELLS)
    return f"""_ai_config_completion() {{
    local current command previous
    COMPREPLY=()
    current="${{COMP_WORDS[COMP_CWORD]}}"
    if (( COMP_CWORD == 1 )); then
        COMPREPLY=( $(compgen -W '{commands}' -- "$current") )
        return
    fi
    command="${{COMP_WORDS[1]}}"
    previous="${{COMP_WORDS[COMP_CWORD-1]}}"
    case "$command" in
        {category_commands})
            if [[ "$previous" == --category ]]; then
                if [[ "$command" == apply ]]; then
                    COMPREPLY=( $(compgen -W '{categories}' -- "$current") )
                else
                    COMPREPLY=( $(compgen -W 'herdr all' -- "$current") )
                fi
            elif [[ "$command" == apply ]]; then
                COMPREPLY=( $(compgen -W '{tools} --category --accept --soft --hard mode' -- "$current") )
            else
                COMPREPLY=( $(compgen -W '{tools} --category' -- "$current") )
            fi
            ;;
        {tool_commands})
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=( $(compgen -W '{tools}' -- "$current") )
            fi
            ;;
        setup)
            if (( COMP_CWORD == 2 )) || [[ "$current" == -* ]]; then
                COMPREPLY=( $(compgen -W '{setup_options}' -- "$current") )
            fi
            ;;
        deploy)
            if [[ "$current" == -* ]]; then
                COMPREPLY=( $(compgen -W '{deploy_options}' -- "$current") )
            fi
            ;;
        hooks)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=( $(compgen -W '{hooks_commands}' -- "$current") )
            fi
            ;;
        memory)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=( $(compgen -W '{memory_commands}' -- "$current") )
            elif [[ "${{COMP_WORDS[2]}}" == handoff ]]; then
                if (( COMP_CWORD == 3 )); then
                    COMPREPLY=( $(compgen -W 'list write restart name claim done remind' -- "$current") )
                elif (( COMP_CWORD == 4 )) && [[ "${{COMP_WORDS[3]}}" == remind ]]; then
                    COMPREPLY=( $(compgen -W 'status enable disable force' -- "$current") )
                elif [[ "${{COMP_WORDS[3]}}" == restart ]]; then
                    COMPREPLY=( $(compgen -W '--model --effort' -- "$current") )
                fi
            fi
            ;;
        agents)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=( $(compgen -W '{agents_commands}' -- "$current") )
            elif [[ "${{COMP_WORDS[2]}}" == restart ]]; then
                COMPREPLY=( $(compgen -W '--stale --handoff --model --effort --dry-run' -- "$current") )
            elif [[ "${{COMP_WORDS[2]}}" == spawn ]]; then
                COMPREPLY=( $(compgen -W 'claude codex agy {spawn_options}' -- "$current") )
            elif [[ "${{COMP_WORDS[2]}}" == reload-plugins ]]; then
                COMPREPLY=( $(compgen -W '--dry-run --wait' -- "$current") )
            elif (( COMP_CWORD == 3 )) && [[ "${{COMP_WORDS[2]}}" == rc ]]; then
                COMPREPLY=( $(compgen -W 'status enable disable' -- "$current") )
            elif [[ "${{COMP_WORDS[2]}}" == tidy ]]; then
                COMPREPLY=( $(compgen -W '--dry-run --yes --older-than-hours --json' -- "$current") )
            elif [[ "${{COMP_WORDS[2]}}" == agy-accounts ]]; then
                COMPREPLY=( $(compgen -W 'setup remove --original --add --default' -- "$current") )
            fi
            ;;
        apps)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=( $(compgen -W 'status setup instructions' -- "$current") )
            elif (( COMP_CWORD == 3 )); then
                COMPREPLY=( $(compgen -W 'muse' -- "$current") )
            fi
            ;;
        autoupdate)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=( $(compgen -W '{autoupdate_commands}' -- "$current") )
            elif (( COMP_CWORD == 3 )); then
                case "${{COMP_WORDS[2]}}" in
                    restart-sessions|reload-plugins|tidy)
                        COMPREPLY=( $(compgen -W 'status enable disable' -- "$current") )
                        ;;
                esac
            fi
            ;;
        completion)
            if (( COMP_CWORD == 2 )); then
                COMPREPLY=( $(compgen -W '{shells}' -- "$current") )
            fi
            ;;
    esac
}}
complete -o default -F _ai_config_completion ai-config acg
"""


def powershell_completion() -> str:
    commands = ", ".join(f"'{value}'" for value in COMMANDS)
    tools = ", ".join(f"'{value}'" for value in TOOLS)
    tool_commands = ", ".join(f"'{value}'" for value in TOOL_COMMANDS)
    category_commands = ", ".join(f"'{value}'" for value in CATEGORY_COMMANDS)
    categories = ", ".join(f"'{value}'" for value in CATEGORIES)
    setup_options = ", ".join(f"'{value}'" for value in SETUP_OPTIONS)
    deploy_options = ", ".join(f"'{value}'" for value in DEPLOY_OPTIONS)
    memory_commands = ", ".join(f"'{value}'" for value in MEMORY_COMMANDS)
    agents_commands = ", ".join(f"'{value}'" for value in AGENTS_COMMANDS)
    spawn_options = ", ".join(f"'{value}'" for value in SPAWN_OPTIONS)
    hooks_commands = ", ".join(f"'{value}'" for value in HOOKS_COMMANDS)
    shells = ", ".join(f"'{value}'" for value in SHELLS)
    return f"""Register-ArgumentCompleter -CommandName @('ai-config', 'acg') -ScriptBlock {{
    param($wordToComplete, $commandAst, $cursorPosition)
    $commands = @({commands})
    $tools = @({tools})
    $toolCommands = @({tool_commands})
    $categoryCommands = @({category_commands})
    $setupOptions = @({setup_options})
    $deployOptions = @({deploy_options})
    $memoryCommands = @({memory_commands})
    $agentsCommands = @({agents_commands})
    $hooksCommands = @({hooks_commands})
    $shells = @({shells})
    $arguments = @(
        $commandAst.CommandElements |
            Select-Object -Skip 1 |
            ForEach-Object {{ $_.Extent.Text }}
    )
    if ($arguments.Count -eq 0 -or ($arguments.Count -eq 1 -and $wordToComplete)) {{
        $candidates = $commands
    }}
    else {{
        $command = $arguments[0]
        if ($categoryCommands -contains $command) {{
            if ($arguments[-1] -eq $wordToComplete) {{
                $previousArgument = $arguments[-2]
            }}
            else {{
                $previousArgument = $arguments[-1]
            }}
            if ($previousArgument -eq '--category') {{
                if ($command -eq 'apply') {{ $candidates = @({categories}) }}
                else {{ $candidates = @('herdr', 'all') }}
            }}
            else {{
                $candidates = $tools + @('--category')
                if ($command -eq 'apply') {{ $candidates += @('--accept', '--soft', '--hard', 'mode') }}
            }}
        }}
        elseif ($toolCommands -contains $command) {{
            if (
                $arguments.Count -eq 1 -or
                ($arguments.Count -eq 2 -and $arguments[-1] -eq $wordToComplete)
            ) {{
                $candidates = $tools
            }}
            else {{
                $candidates = @()
            }}
        }}
        elseif ($command -eq 'setup') {{
            if ($arguments[-1] -eq $wordToComplete) {{
                $previousArgument = $arguments[-2]
            }}
            else {{
                $previousArgument = $arguments[-1]
            }}
            if ($previousArgument -eq '--data-dir') {{
                [System.Management.Automation.CompletionCompleters]::CompleteFilename(
                    $wordToComplete
                )
                return
            }}
            $candidates = $setupOptions
        }}
        elseif ($command -eq 'deploy') {{
            $candidates = $deployOptions
        }}
        elseif ($command -eq 'hooks') {{
            if (
                $arguments.Count -eq 1 -or
                ($arguments.Count -eq 2 -and $arguments[-1] -eq $wordToComplete)
            ) {{
                $candidates = $hooksCommands
            }}
            else {{
                $candidates = @()
            }}
        }}
        elseif ($command -eq 'memory') {{
            if (
                $arguments.Count -eq 1 -or
                ($arguments.Count -eq 2 -and $arguments[-1] -eq $wordToComplete)
            ) {{
                $candidates = $memoryCommands
            }}
            elseif ($arguments[1] -eq 'handoff') {{
                $position = $arguments.Count
                if ($wordToComplete) {{ $position -= 1 }}
                if ($position -eq 2) {{
                    $candidates = @('list', 'write', 'restart', 'name', 'claim', 'done', 'remind')
                }}
                elseif ($position -eq 3 -and $arguments[2] -eq 'remind') {{
                    $candidates = @('status', 'enable', 'disable', 'force')
                }}
                elseif ($position -ge 3 -and $arguments[2] -eq 'restart') {{
                    $candidates = @('--model', '--effort')
                }}
                else {{ $candidates = @() }}
            }}
            else {{
                $candidates = @()
            }}
        }}
        elseif ($command -eq 'agents') {{
            if (
                $arguments.Count -eq 1 -or
                ($arguments.Count -eq 2 -and $arguments[-1] -eq $wordToComplete)
            ) {{
                $candidates = $agentsCommands
            }}
            elseif ($arguments[1] -eq 'restart') {{
                $candidates = @('--stale', '--handoff', '--model', '--effort', '--dry-run')
            }}
            elseif ($arguments[1] -eq 'spawn') {{
                $candidates = @('claude', 'codex', 'agy', {spawn_options})
            }}
            elseif ($arguments[1] -eq 'reload-plugins') {{
                $candidates = @('--dry-run', '--wait')
            }}
            elseif ($arguments[1] -eq 'rc') {{
                $candidates = @('status', 'enable', 'disable')
            }}
            elseif ($arguments[1] -eq 'tidy') {{
                $candidates = @('--dry-run', '--yes', '--older-than-hours', '--json')
            }}
            elseif ($arguments[1] -eq 'agy-accounts') {{
                $candidates = @('setup', 'remove', '--original', '--add', '--default')
            }}
            else {{
                $candidates = @()
            }}
        }}
        elseif ($command -eq 'apps') {{
            if (
                $arguments.Count -eq 1 -or
                ($arguments.Count -eq 2 -and $arguments[-1] -eq $wordToComplete)
            ) {{
                $candidates = @('status', 'setup', 'instructions')
            }}
            else {{
                $candidates = @('muse')
            }}
        }}
        elseif ($command -eq 'autoupdate') {{
            if (
                $arguments.Count -eq 1 -or
                ($arguments.Count -eq 2 -and $arguments[-1] -eq $wordToComplete)
            ) {{
                $candidates = @('status', 'enable', 'disable', 'run', 'restart-sessions', 'reload-plugins', 'tidy')
            }}
            elseif ($arguments[1] -in @('restart-sessions', 'reload-plugins', 'tidy')) {{
                $candidates = @('status', 'enable', 'disable')
            }}
            else {{
                $candidates = @()
            }}
        }}
        elseif ($command -eq 'completion') {{
            if (
                $arguments.Count -eq 1 -or
                ($arguments.Count -eq 2 -and $arguments[-1] -eq $wordToComplete)
            ) {{
                $candidates = $shells
            }}
            else {{
                $candidates = @()
            }}
        }}
        else {{
            $candidates = @()
        }}
    }}
    $candidates |
        Where-Object {{ $_ -like "$wordToComplete*" }} |
        Sort-Object -Unique
}}
"""


def render_completion(shell: str) -> str:
    if shell == "bash":
        return bash_completion()
    if shell == "powershell":
        return powershell_completion()
    raise ValueError(f"Unsupported completion shell: {shell}")
