(field_access object: (this) @qualifier field: (identifier) @name)
; `Pool.SIZE`: a name written as a type's
(field_access object: (identifier) @qualifier field: (identifier) @name)
; `this.car.make`: a field of a field whose type the file says
(field_access object: (field_access object: (this) field: (identifier)) @qualifier field: (identifier) @name)
