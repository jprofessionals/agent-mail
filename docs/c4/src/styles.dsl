styles {
    element "Element" {
        color #ffffff
        stroke #2d3748
        strokeWidth 2
        shape RoundedBox
    }

    element "Person" {
        background #1f77b4
        color #ffffff
        shape Person
    }

    element "Software System" {
        background #2d3748
        color #ffffff
    }

    element "Container" {
        background #2b6cb0
        color #ffffff
    }

    element "Boundary" {
        color #2d3748
        background #ffffff
        stroke #718096
    }

    element "External" {
        background #edf2f7
        color #1a202c
        stroke #718096
    }

    element "Database" {
        shape Cylinder
    }

    element "SensitiveData" {
        background #742a2a
        color #ffffff
    }

    element "Identity" {
        background #553c9a
        color #ffffff
    }

    element "Admin" {
        background #975a16
        color #ffffff
    }

    relationship "Relationship" {
        color #4a5568
        thickness 2
    }
}
