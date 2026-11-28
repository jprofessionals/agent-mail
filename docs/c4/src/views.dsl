systemContext mail "SystemContext" {
    title "Agent Mail - System Context (C4 Level 1)"
    description "Who uses Agent Mail and which external systems participate in role work."
    include operator agents launcher mail
    autoLayout tb 400 180
}

container mail "Containers" {
    title "Agent Mail - Containers (C4 Level 2)"
    description "Local runtime responsibilities, shared state and optional session launching."
    include operator agents launcher mail.cli mail.tui mail.mcp mail.daemon mail.spool mail.config
    exclude directRun
    properties {
        "plantuml.includes" "/src/container-layout.puml"
    }
    autoLayout tb 400 180
}
