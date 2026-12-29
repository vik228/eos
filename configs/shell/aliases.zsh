alias ll='eza -la --icons --git'
alias lt='eza --tree --level=2 --icons'
alias cat='bat'
alias lg='lazygit'
alias gs='git status'
alias ga='git add'
alias gc='git commit'
alias gp='git push'
alias gpl='git pull'
alias v='nvim'
alias c='clear'


# Optional machine-owned aliases, kept outside version control.
[[ ! -f "${EOS_ROOT}/configs/shell/aliases.local.zsh" ]] || source "${EOS_ROOT}/configs/shell/aliases.local.zsh"
