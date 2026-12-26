/**
 * A contract type as a server of another version may send it: any field can be
 * missing or null, and a value from a list can be one this build doesn't know.
 */
export type Served<T> = T extends string
  ? string
  : T extends readonly (infer Item)[]
    ? Served<Item>[]
    : T extends object
      ? { [Field in keyof T]?: Served<T[Field]> | null }
      : T;
