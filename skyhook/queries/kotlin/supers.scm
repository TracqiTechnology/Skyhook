; A type's supertypes: `class Room : Repository, Base(x), Api by delegate`. @name is the
; type declared, @super a type it extends or implements.
(class_declaration (identifier) @name (delegation_specifiers (delegation_specifier [(user_type) @super (constructor_invocation (user_type) @super) (explicit_delegation (user_type) @super)])))
(object_declaration (identifier) @name (delegation_specifiers (delegation_specifier [(user_type) @super (constructor_invocation (user_type) @super) (explicit_delegation (user_type) @super)])))
(companion_object (identifier) @name (delegation_specifiers (delegation_specifier [(user_type) @super (constructor_invocation (user_type) @super) (explicit_delegation (user_type) @super)])))
