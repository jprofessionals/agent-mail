workspace "Agent Mail" "Local role-oriented work routing: system context and containers." {
    !identifiers hierarchical
    !impliedRelationships false

    model {
        !include model.dsl
    }

    views {
        properties {
            "plantuml.skinparams" "backgroundColor=#ffffff"
        }
        !include views.dsl
        !include styles.dsl
    }
}
